"""audiogadget host pipeline.

Phase 0 (works right now, no gadget needed):
    python3 host/main.py --wav /tmp/hello.wav "polymarket just moved five points"

Phase 1 (gadget connected on the LAN):
    python3 host/main.py "some text"          # streams to the board's speaker

Phase 2 (live tweets, needs a paid X read tier):
    X_BEARER_TOKEN=... python3 host/main.py --live --users Polymarket,Kalshi

Hourly digest (X_BEARER_TOKEN in env or .env; combine with --ai to keep talking to her):
    python3 host/main.py --hourly --ai
"""

from __future__ import annotations

import argparse
import os
import queue
import re
import sys
import threading
import time
import wave

from answerer import (
    load_api_key,
    DEFAULT_EFFORT,
    DEFAULT_MODEL as DEFAULT_ASK_MODEL,
    DEFAULT_TIMEOUT as DEFAULT_ASK_TIMEOUT,
    HISTORY_FILE,
    AnswerError,
    OpenCodeGoAnswerer,
)
from asr import WhisperASR
from digest import DEFAULT_PER_ACCOUNT, HourlyDigest, run_hourly
from feed import MarketFeed, XFeed
from samsung_tv import SamsungTV
from stream_server import PCMStream
from friend import FRIEND_HISTORY_FILE, PERSONA_FILES, FriendAnswerer, is_forget_request
from tts import make_tts
from wake import DEFAULT_MODEL as DEFAULT_WAKE_MODEL, OpenAIReply, WakeAssistant
from wiki import (
    DEFAULT_WORDS as DEFAULT_WIKI_WORDS,
    WikiWriter,
    is_wiki_request,
    spoken_block,
    trim_to_words,
)


def write_wav(path: str, pcm: bytes, sample_rate: int, channels: int = 1) -> None:
    with wave.open(path, "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(2)
        w.setframerate(sample_rate)
        w.writeframes(pcm)


def advertise(port: int, name: str = "audiogadget"):
    """Announce the stream over Bonjour (_audiogadget._tcp) so the board finds
    this Mac by service name, not by an IP address that DHCP can change.

    macOS ships `dns-sd`; the registration lives as long as the child process.
    Returns the process (terminate it on exit) or None where dns-sd is missing.
    """
    import atexit
    import shutil
    import subprocess

    exe = shutil.which("dns-sd")
    if not exe:
        print("bonjour: dns-sd not found; the board will use its fixed URL", file=sys.stderr)
        return None
    proc = subprocess.Popen([exe, "-R", name, "_audiogadget._tcp", "local", str(port),
                             "path=/stream"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    atexit.register(proc.terminate)
    # `kill`/launchd send SIGTERM, which skips atexit: turn it into a normal exit
    # so the announcement never outlives the server it points at.
    import signal
    if signal.getsignal(signal.SIGTERM) in (signal.SIG_DFL, None):
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    print(f"bonjour: advertising _audiogadget._tcp '{name}' on port {port}")
    return proc


def wait_for_listener(stream: PCMStream, timeout: float) -> bool:
    if stream.listener_count:
        return True
    if timeout <= 0:
        return False
    sys.stderr.write(f"waiting up to {timeout:.0f}s for the gadget to connect...\n")
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if stream.listener_count:
            return True
        time.sleep(0.2)
    return False


_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")
_ABBREV = ("Mr.", "Mrs.", "Ms.", "Dr.", "vs.", "e.g.", "i.e.", "Inc.", "U.S.")


def split_sentences(text: str, max_chars: int = 300) -> list[str]:
    """Split on sentence boundaries so playback can start after sentence one.

    `say` (and most TTS) must finish a whole utterance before returning audio,
    so long input is dead air. Feeding one sentence at a time, with synthesis
    running ahead in a thread, turns a 3.5 s stall into a ~1.5 s one.
    """
    text = " ".join(text.split())
    if not text:
        return []
    rough = _SENTENCE_END.split(text)
    merged: list[str] = []
    for chunk in rough:
        if merged and (len(merged[-1]) < 40 or merged[-1].endswith(_ABBREV)):
            merged[-1] = f"{merged[-1]} {chunk}"
        else:
            merged.append(chunk)
    out: list[str] = []
    for chunk in merged:
        while len(chunk) > max_chars:
            cut = chunk.rfind(" ", 0, max_chars)
            cut = cut if cut > 0 else max_chars
            out.append(chunk[:cut].strip())
            chunk = chunk[cut:].strip()
        if chunk:
            out.append(chunk)
    return out


def speak_text(tts, stream, text: str, chunk_ms: int = 20, should_stop=None) -> float:
    """Synthesise ahead while playing. Returns seconds of audio sent."""
    sentences = split_sentences(text)
    if not sentences:
        return 0.0

    done = object()
    q: "queue.Queue" = queue.Queue(maxsize=3)

    def producer():
        try:
            for sentence in sentences:
                q.put(tts.synthesize(sentence))
        finally:
            q.put(done)

    threading.Thread(target=producer, name="tts", daemon=True).start()

    stream.cancel.clear()
    started = time.perf_counter()
    first_audio = None
    total = 0.0
    while True:
        pcm = q.get()
        if pcm is done:
            break
        if stream.cancel.is_set() or (should_stop is not None and should_stop()):
            sys.stderr.write("  speech cancelled by user\n")
            break
        if first_audio is None:
            first_audio = time.perf_counter() - started
            sys.stderr.write(f"  time-to-first-audio {first_audio * 1000:.0f} ms\n")
        total += stream.feed_paced(pcm, chunk_ms)
    stream.drain(0.4)
    return total


# One voice at a time: answers, wiki essays and the hourly digest all take this.
SPEAK_LOCK = threading.Lock()


def say_one(tts, stream, text: str, should_stop=None) -> None:
    if not stream.listener_count:
        sys.stderr.write("  no listener, dropped\n")
        return
    sys.stderr.write(f"  speaking {len(text)} chars -> {stream.listener_count} listener(s)\n")
    speak_text(tts, stream, text, should_stop=should_stop)


def run_wiki(writer, topic: str, say, should_stop=lambda: False) -> dict:
    """Write an essay with OpenAI and speak it block by block as it streams in.

    A reader thread drains the HTTP stream into a queue so the connection is
    never stalled while a long paragraph is being spoken.
    """
    if writer is None or isinstance(writer, str):
        say("Wiki mode needs an OpenAI key in the dot env file.")
        return {"mode": "wiki", "error": writer or "wiki disabled"}
    if not topic:
        say("Say wiki, followed by a topic.")
        return {"mode": "wiki", "error": "no topic"}

    say(f"Looking up {topic}.")
    blocks: "queue.Queue" = queue.Queue()
    end = object()

    def reader():
        try:
            for block in writer.stream(topic, should_stop):
                blocks.put(block)
        except Exception as exc:  # spoken by the speaker loop
            blocks.put(exc)
        finally:
            blocks.put(end)

    threading.Thread(target=reader, name="wiki-reader", daemon=True).start()
    spoken = 0
    error = None
    # Hard cap on speech even if the model overshoots: ~30 s at the target,
    # 1.3x for leeway. The full text is still saved.
    budget = int(getattr(writer, "words", 90) * 1.3)
    while True:
        item = blocks.get()
        if item is end:
            break
        if should_stop():
            continue  # keep draining until the reader notices and ends
        if isinstance(item, Exception):
            error = f"{type(item).__name__}: {item}"
            say(getattr(item, "spoken", "The article could not be written."))
            continue
        text = spoken_block(item)
        if text and budget <= 0:
            continue  # over budget: keep draining so the saved copy is complete
        if text:
            text, used = trim_to_words(text, budget)
            budget = max(0, budget - used)
            print(f"  wiki: {text[:100]}{'...' if len(text) > 100 else ''}")
            say(text)
            spoken += 1
    info = getattr(writer, "last", {}) or {}
    path = writer.save()
    status = "interrupted" if should_stop() else info.get("status")
    print(f"  wiki done: {status}, {spoken} block(s), first text "
          f"{info.get('first_text_s')} s, total {info.get('seconds')} s, saved {path}")
    return {"mode": "wiki", "topic": topic, "status": status, "blocks": spoken,
            "file": path, "error": error}


def build_ai_handler(tts, stream, asr, answerer, wiki=None):
    """Transcribe -> answer -> speak. Runs on the HTTP thread handling /ask.

    Replies are spoken on a background thread and /ask returns as soon as the
    text is ready, so the board's button is free during speech: pressing it
    interrupts, and a quick tap just stops the voice. "wiki <topic>" starts an
    essay the same way.
    """
    lock = SPEAK_LOCK

    def speak_async(target, *args):
        generation = stream.interrupts
        stop = lambda: stream.interrupts != generation  # noqa: E731

        def say(text):
            if not stop():
                with lock:
                    say_one(tts, stream, text, should_stop=stop)

        if target is None:
            threading.Thread(target=say, args=args, name="speak", daemon=True).start()
        else:
            threading.Thread(target=target, args=args + (say, stop), name="speak",
                             daemon=True).start()

    def handle(wav_bytes: bytes) -> dict:
        started = time.perf_counter()
        transcript = asr.transcribe(wav_bytes)
        if not transcript.strip():
            speak_async(None, "I didn't catch that.")
            return {"transcript": "", "answer": "I didn't catch that.", "no_speech": True}
        topic = is_wiki_request(transcript)
        if topic is not None:
            speak_async(run_wiki, wiki, topic)
            return {"transcript": transcript, "mode": "wiki", "topic": topic}
        if is_forget_request(transcript) and hasattr(answerer, "forget"):
            answerer.forget()
            reply = "Okay. I've forgotten everything we talked about."
            print("  friend memory wiped (backup kept as .friend_memory.md.bak)")
            speak_async(None, reply)
            return {"transcript": transcript, "answer": reply, "forgot": True}
        asked = time.perf_counter()
        try:
            answer = answerer.ask(transcript)
        except Exception as exc:
            # Say *why* out loud: a silent speaker after a question looks broken.
            spoken = getattr(exc, "spoken", "Sorry, I couldn't get an answer.")
            speak_async(None, spoken)
            # Keep the transcript: it proves STT worked even if the model didn't.
            return {
                "transcript": transcript,
                "error": f"{type(exc).__name__}: {exc}",
                "spoken_error": spoken,
                "seconds": round(time.perf_counter() - started, 2),
            }
        model_s = time.perf_counter() - asked
        speak_async(None, answer)
        cost = f", cost {answerer.last_cost}" if answerer.last_cost is not None else ""
        print(f"  session {answerer.session[:12]} turn {answerer.turns}, "
              f"model {model_s:.2f}s{cost}")
        return {
            "transcript": transcript,
            "answer": answer,
            "session": answerer.session,
            "turn": answerer.turns,
            "model_seconds": round(model_s, 2),
            "seconds": round(time.perf_counter() - started, 2),
        }

    return handle


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="tweets -> speech -> ESP32 speaker")
    ap.add_argument("text", nargs="*", help="text to speak (Phase 0/1)")
    ap.add_argument("--wav", help="write the audio to a .wav instead of streaming")
    ap.add_argument("--tts", default="auto",
                    choices=["auto", "openrouter", "openai", "piper", "macos"],
                    help="auto = OpenRouter natural voice if OPENROUTER_API_KEY is set, else Piper; "
                         "openai = gpt-4o-mini-tts with OPENAI_API_KEY")
    ap.add_argument("--or-model", default=None,
                    help="speech model for --tts openrouter/openai (defaults "
                         "elevenlabs/eleven-flash-v2.5 / gpt-4o-mini-tts)")
    ap.add_argument("--or-voice", default=None,
                    help="voice: openrouter e.g. sarah, george, alice; openai e.g. coral, "
                         "alloy, ash, nova, sage, shimmer")
    ap.add_argument("--or-speed", default=None, type=float,
                    help="speaking speed, within the model's range (ElevenLabs 0.7-1.2)")
    ap.add_argument("--voice", help="macOS voice name, e.g. 'Samantha'")
    ap.add_argument("--rate", default=180, type=int, help="words per minute (macOS)")
    ap.add_argument("--piper-model", help="path to a piper .onnx voice")
    ap.add_argument("--host", default="0.0.0.0", help="bind address")
    ap.add_argument("--port", default=8654, type=int)
    ap.add_argument("--token", default=None, help="shared secret for /stream")
    ap.add_argument("--lead-ms", default=400, type=int,
                    help="how far ahead of real time to send audio (jitter buffer)")
    ap.add_argument("--wait", default=20.0, type=float,
                    help="seconds to wait for the gadget at startup")
    ap.add_argument("--live", action="store_true", help="poll market/tweet news instead of text")
    ap.add_argument("--source", default="both", choices=["markets", "tweets", "both"],
                    help="where the news comes from (markets = free, tweets needs Basic tier)")
    ap.add_argument("--users", default="Polymarket,Kalshi",
                    help="X accounts to follow when --source includes tweets")
    ap.add_argument("--serve", action="store_true",
                    help="keep the stream open and speak each line from stdin")
    ap.add_argument("--once", action="store_true", help="with --live: poll once and exit")
    ap.add_argument("--min-volume", default=50000.0, type=float,
                    help="ignore markets trading less than this per 24h")
    ap.add_argument("--move-cents", default=8, type=int,
                    help="speak a market when its probability moves this many cents")
    ap.add_argument("--max-items", default=3, type=int,
                    help="at most this many items per poll")
    ap.add_argument("--interval", default=45.0, type=float, help="poll seconds")
    ap.add_argument("--ai", action="store_true",
                    help="attach whisper.cpp STT + OpenCode Go answers to POST /ask")
    ap.add_argument("--wake", action="store_true",
                    help="serve Sarah using local Whisper and short OpenAI answers")
    ap.add_argument("--wake-model", help=f"OpenAI text model for Sarah (default: {DEFAULT_WAKE_MODEL})")
    streaming = ap.add_mutually_exclusive_group()
    streaming.add_argument("--wake-claude", action="store_true",
                           help="stream Claude replies to ElevenLabs via OpenRouter")
    ap.add_argument("--claude-web", action="store_true",
                    help="allow Claude to choose one web search per answer")
    ap.add_argument("--claude-model", help="Anthropic model for --wake-claude")
    streaming.add_argument("--wake-realtime", action="store_true",
                    help="use OpenAI Realtime audio for general Sarah questions")
    ap.add_argument("--realtime-model", default=None,
                    help="Realtime model (default: gpt-realtime-2.1-mini)")
    ap.add_argument("--realtime-voice", default=None,
                    help="OpenAI Realtime voice (default: marin)")
    ap.add_argument("--asr-model", default=None, help="path to ggml whisper model")
    ap.add_argument("--ask-model", default=os.environ.get("OPENCODE_MODEL", DEFAULT_ASK_MODEL),
                    help="OpenCode Go model id, e.g. deepseek-v4.1-flash (env OPENCODE_MODEL)")
    ap.add_argument("--ask-timeout", default=DEFAULT_ASK_TIMEOUT, type=float,
                    help="seconds to wait for the model before saying it timed out")
    ap.add_argument("--ask-effort", default=DEFAULT_EFFORT,
                    help="reasoning effort sent to the model ('' to omit)")
    ap.add_argument("--ask-text", default=None,
                    help="ask one typed question (no mic, no STT), print and speak the answer")
    ap.add_argument("--wiki-model", default=None,
                    help="OpenAI model for 'wiki ...' essays (default: newest gpt-N on the key)")
    ap.add_argument("--wiki-words", default=DEFAULT_WIKI_WORDS, type=int,
                    help="target wiki answer length in words (90 is ~30 s spoken)")
    ap.add_argument("--wiki-effort", default="low",
                    help="reasoning effort for essays ('' to omit)")
    ap.add_argument("--wiki-no-search", action="store_true",
                    help="write essays without OpenAI web search (faster, no citations)")
    ap.add_argument("--new-session", action="store_true",
                    help="forget the previous conversation and start a new one")
    ap.add_argument("--history-file", default=None,
                    help="where recent exchanges are kept (default .friend_history.json, "
                         "or .ask_history.json with --persona assistant)")
    ap.add_argument("--persona", default=os.environ.get("AUDIOGADGET_PERSONA", "friend"),
                    choices=["friend", "girlfriend", "assistant"],
                    help="friend = old friend (friend.md); girlfriend = affectionate partner "
                         "(girlfriend.md); both keep long-term memory. assistant = short "
                         "factual answers. Env AUDIOGADGET_PERSONA sets the default.")
    ap.add_argument("--persona-file", default=None,
                    help="custom personality text (overrides the --persona file)")
    ap.add_argument("--hourly", action="store_true",
                    help="at the top of every hour, read the past hour's most-liked posts "
                         "from --hourly-users (needs X_BEARER_TOKEN in env or .env)")
    ap.add_argument("--hourly-users", default="Kalshi,Polymarket",
                    help="X accounts for --hourly")
    ap.add_argument("--hourly-per-account", default=DEFAULT_PER_ACCOUNT, type=int,
                    help="top posts read per account each hour")
    ap.add_argument("--hourly-now", action="store_true",
                    help="also read a digest immediately at startup (for testing)")
    ap.add_argument("--no-advertise", action="store_true",
                    help="don't announce the stream over Bonjour (the board then needs "
                         "the fixed URL it was flashed with)")
    ap.add_argument("--print-only", action="store_true")
    args = ap.parse_args(argv)

    if args.wake and (args.print_only or args.wav or args.ask_text):
        ap.error("--wake requires the gadget server")
    if (args.wake_realtime or args.wake_claude) and not args.wake:
        ap.error("streaming replies require --wake")
    if args.claude_web and not args.wake_claude:
        ap.error("--claude-web requires --wake-claude")
    if args.wake_claude:
        if args.tts not in ("auto", "openrouter"):
            ap.error("--wake-claude requires OpenRouter speech")
        args.tts = "openrouter"

    tts = make_tts(
        args.tts,
        voice=args.voice,
        rate=args.rate,
        piper_model=args.piper_model,
        or_model=args.or_model,
        or_voice=args.or_voice,
        or_speed=args.or_speed,
    )
    if (args.wake and args.or_speed is None and
            getattr(tts, "model", "").startswith(("elevenlabs/eleven-flash-", "elevenlabs/eleven-multilingual-v2"))):
        tts.speed = 0.95

    if args.wav:
        text = " ".join(args.text) or sys.stdin.read()
        pcm = tts.synthesize(text.strip())
        write_wav(args.wav, pcm, tts.sample_rate)
        print(f"{args.wav}: {len(pcm) / 1024:.0f} KiB @ {tts.sample_rate} Hz")
        return 0

    wake = None
    if args.wake:
        try:
            tv = SamsungTV.configured()
        except ValueError as exc:
            print(f"Samsung TV setup: {exc}", file=sys.stderr)
            tv = None
        try:
            realtime = None
            if args.wake_realtime:
                from realtime import RealtimeReply
                realtime = RealtimeReply(args.realtime_model, args.realtime_voice)
            elif args.wake_claude:
                from claude_voice import ClaudeVoice
                realtime = ClaudeVoice(tts, args.claude_model, web_search=args.claude_web)
            memory = None
            if realtime is not None:
                from card_service import CardClient
                from conversation_memory import MemoryCoordinator
                memory = MemoryCoordinator(CardClient(), session_only=args.wake_claude)
                memory.start()
            wake = WakeAssistant(WhisperASR(args.asr_model), OpenAIReply(args.wake_model), tts,
                                 local_command=tv, realtime=realtime, memory=memory)
        except (FileNotFoundError, ValueError) as exc:
            print(f"wake setup failed: {exc}", file=sys.stderr)
            return 2
        if tv is not None:
            tv.start_remote()

    stream = None
    if not args.print_only:
        stream = PCMStream(
            sample_rate=tts.sample_rate,
            host=args.host,
            port=args.port,
            token=args.token,
            lead_ms=args.lead_ms,
        )
        stream.wake_handler = wake
        stream.start()
        print(f"stream endpoint: {stream.url}")
        if not args.no_advertise:
            advertise(args.port)
        print(f"tts: {tts.name} @ {tts.sample_rate} Hz mono s16le"
              + (f" ({tts.model}, voice {tts.voice}, fallback "
                 f"{tts.fallback.name if tts.fallback else 'none'})" if tts.name in ("openrouter", "openai") else ""))
    else:
        print(f"tts: {tts.name} @ {tts.sample_rate} Hz mono s16le (print-only, no server)")

    def make_answerer():
        common = dict(timeout=args.ask_timeout, effort=args.ask_effort,
                      fresh=args.new_session)
        if args.persona in PERSONA_FILES:
            return FriendAnswerer(args.ask_model,
                                  persona_file=args.persona_file or PERSONA_FILES[args.persona],
                                  history_file=args.history_file or FRIEND_HISTORY_FILE,
                                  **common)
        return OpenCodeGoAnswerer(args.ask_model,
                                  history_file=args.history_file or HISTORY_FILE, **common)

    def make_wiki():
        try:
            return WikiWriter(args.wiki_model, words=args.wiki_words,
                              effort=args.wiki_effort, search=not args.wiki_no_search)
        except Exception as exc:
            print(f"wiki disabled: {type(exc).__name__}: {exc}", file=sys.stderr)
            return f"{type(exc).__name__}: {exc}"

    if args.ask_text and is_wiki_request(args.ask_text) is not None:
        # "wiki <topic>" typed instead of spoken: print the essay, speak it if a board is there.
        have_board = stream is not None and wait_for_listener(stream, args.wait)

        def say(text):
            print(f"> {text}")
            if have_board:
                say_one(tts, stream, text)

        result = run_wiki(make_wiki(), is_wiki_request(args.ask_text), say)
        if stream is not None:
            stream.stop()
        return 1 if result.get("error") else 0

    if args.ask_text:
        # US-16.1: exercise the model + speech path without a microphone.
        try:
            answerer = make_answerer()
            started = time.perf_counter()
            answer = answerer.ask(args.ask_text)
        except (AnswerError, FileNotFoundError) as exc:
            print(f"ask failed: {exc}", file=sys.stderr)
            return 1
        print(f"answer ({time.perf_counter() - started:.2f}s, {answerer.model}, "
              f"turn {answerer.turns}): {answer}")
        if stream is not None and wait_for_listener(stream, args.wait):
            say_one(tts, stream, answer)
            time.sleep(0.5)
        if stream is not None:
            stream.stop()
        return 0

    if args.ai and stream is not None:
        try:
            asr = WhisperASR(args.asr_model)
            answerer = make_answerer()
            wiki = make_wiki()
            stream.question_handler = build_ai_handler(tts, stream, asr, answerer, wiki)
            print(f"ai: {asr.name} ({os.path.basename(asr.model_path)}) + "
                  f"{answerer.name}/{answerer.model} ({answerer.base_url})")
            print(f"    session {answerer.session[:12]} "
                  f"({'new' if args.new_session or not answerer.turns else 'resumed'}, "
                  f"{answerer.turns} earlier turn(s))")
            if isinstance(answerer, FriendAnswerer):
                notes = answerer.notes()
                print(f"    friend: personality {os.path.relpath(answerer.persona_file)}, "
                      f"notes {len(notes.split())} words "
                      f"({os.path.relpath(answerer.memory_file)}); say 'forget everything' to wipe")
            if isinstance(wiki, WikiWriter):
                print(f"    wiki: say 'wiki <topic>' -> {wiki.name}/{wiki.model}, "
                      f"~{wiki.words} words, web search {'on' if wiki.search else 'off'}")
            print("    POST a 16 kHz mono WAV to /ask to hear an answer")
        except Exception as exc:
            print(f"ai disabled: {type(exc).__name__}: {exc}", file=sys.stderr)

    if args.hourly:
        try:
            digest = HourlyDigest(args.hourly_users.split(","),
                                  bearer_token=load_api_key(name="X_BEARER_TOKEN"),
                                  per_account=args.hourly_per_account)
        except (FileNotFoundError, RuntimeError) as exc:
            print(f"hourly digest disabled: {exc}", file=sys.stderr)
            if stream is not None:
                stream.stop()
            return 2
        print(f"hourly: top {args.hourly_per_account} post(s) each from "
              f"{', '.join('@' + u for u in digest.users)} at the top of every hour")

        def say_digest(line):
            if stream is None:
                return
            generation = stream.interrupts  # a button tap skips the current post
            with SPEAK_LOCK:
                say_one(tts, stream, line,
                        should_stop=lambda: stream.interrupts != generation)

        if stream is not None:
            wait_for_listener(stream, args.wait)
        try:
            run_hourly(digest, say_digest, now_now=args.hourly_now)
        except KeyboardInterrupt:
            pass
        finally:
            digest.close()
            if stream is not None:
                stream.stop()
        return 0

    try:
        if args.serve:
            print("serving. type a line + Enter to speak it, Ctrl-D to quit.")
            wait_for_listener(stream, args.wait)
            for line in sys.stdin:
                text = line.strip()
                if not text:
                    continue
                if not stream.listener_count:
                    print("no listener connected; skipped", file=sys.stderr)
                    continue
                say_one(tts, stream, text)
            return 0
        if args.wake and not args.live:
            model = wake.realtime.model if wake.realtime is not None else wake.answer.model
            print(f"wake: listening for Sarah with {wake.asr.name} and {model}")
            if wake.realtime is not None:
                if args.wake_realtime:
                    wake.realtime.warm_up()
                wake.asr.warm_up()
                print(f"wake: Streaming audio enabled ({wake.realtime.model}, voice {wake.realtime.voice})")
            if wake.local_command is not None:
                print("wake: Samsung TV voice commands enabled")
            while True:
                time.sleep(1)
        if args.live:
            feeds = []
            if args.source in ("markets", "both"):
                feeds.append(MarketFeed(
                    min_volume=args.min_volume,
                    move_cents=args.move_cents,
                    max_items=args.max_items,
                ))
            if args.source in ("tweets", "both"):
                try:
                    feeds.append(XFeed(args.users.split(",")))
                except RuntimeError as exc:
                    print(f"tweets disabled: {exc}", file=sys.stderr)
                    if args.source == "tweets":
                        return 2
            if not args.print_only:
                wait_for_listener(stream, args.wait)
            while True:
                items = []
                for feed in feeds:
                    if getattr(feed, "retry_after", 0) > time.time():
                        continue
                    items.extend(feed.poll())
                items.sort(key=lambda i: i.score, reverse=True)
                for item in items[: args.max_items]:
                    print(f"[{item.source}/{item.kind}] {item.text}")
                    if not args.print_only:
                        say_one(tts, stream, item.text)
                if args.once:
                    return 0
                time.sleep(args.interval)
        else:
            text = " ".join(args.text) or sys.stdin.read()
            text = text.strip()
            if not text:
                print("nothing to say", file=sys.stderr)
                return 2
            if args.print_only:
                print(text)
                return 0
            if not wait_for_listener(stream, args.wait):
                print("no listener; use --print-only or --wav to test", file=sys.stderr)
                return 1
            say_one(tts, stream, text)
            time.sleep(0.5)
            if not stream.listener_count:
                print("gadget disconnected during playback", file=sys.stderr)
                return 1
            return 0
    except KeyboardInterrupt:
        return 130
    finally:
        if stream is not None:
            stream.stop()
        if wake is not None and args.wake_realtime:
            wake.realtime.close()
        if wake is not None and wake.memory is not None:
            wake.memory.close()
        if wake is not None and wake.local_command is not None:
            wake.local_command.stop_remote()


def clean_for_print(username: str, text: str) -> str:
    return f"@{username}: {text}"


if __name__ == "__main__":
    raise SystemExit(main())
