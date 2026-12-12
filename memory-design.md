# AudioGadget conversation memory

## Intended behavior

Sarah keeps the text of accepted conversations on the microSD card in the
AudioGadget. The current conversation accompanies each general Realtime
request, so follow-up questions can refer to previous turns. The laptop
continues to handle speech recognition, OpenAI, USB, TV control, and XDIS.
Only speech accepted by the wake-word or BOOT-button flow is recorded.
Save the recognized question and Sarah's spoken transcript, including local
TV command confirmations. Do not save raw audio or unrelated ambient speech.

The proposed active-memory budget is 24 KiB of UTF-8 text, with a warning at
20 KiB. This is an application byte limit, not an exact model token count.
Reserve additional capacity for instructions, the current question and the
response. Enforce a separate maximum per turn and explain an oversized
request instead of silently dropping prior context.

After the turn that reaches the warning threshold, Sarah says: “My
conversation memory is nearly full. I'll start a new conversation after this
reply. The transcript will stay on the SD card.” Reset the active conversation
only after the board confirms that the warning finished playing. Start the next
accepted request in a new conversation and retain the old transcript on the
card. If the warning is interrupted or the board restarts before confirmation,
repeat it before resetting.

## Card and transport

Use the board's one-bit SDMMC interface, CLK GPIO40, CMD GPIO42 and D0 GPIO41.
Verify the select wiring and expander configuration against the actual board.
Mount an existing compatible filesystem without formatting it. Never format,
erase, or repartition a card as a recovery action.

Extend the existing acknowledged USB protocol with versioned memory operations
and bounded chunks. The ESP32 owns the filesystem. The laptop requests the
active conversation at startup, sends completed transcript records to the
board, and waits for durable write acknowledgements. Memory I/O must not block
audio and XDIS indefinitely. Transfers must support cancellation, timeout and
recovery after USB reconnect.

Keep a bounded laptop RAM cache for assembling Realtime requests. Rebuild it
from the card after reconnect or restart. The SD card is the source of truth.

## Storage and recovery

Use the dedicated /sdcard/SARAH/ directory. FAT long filenames are disabled in
the current firmware, so each immutable JSON event is addressed by a 32-digit
hexadecimal ID split over three 8-character directories and an 8.3 filename.
Each event points to its predecessor. Two checksummed, alternating HEAD files
identify the latest committed event; on recovery, use the newest valid copy.
Events carry a format version, the user and assistant text, and the warning or
reset state. Preserve the old linked chain when the active context resets.

Give records unique IDs and acknowledge only after flushing. Retry an
unacknowledged record with the same ID and deduplicate it on the board.
Validate the chain at startup and rebuild the byte count. An incomplete
temporary record is never the head. Persist warning completion before resetting. If
playback confirmation and persistence are separated by a crash, repeat the
warning rather than reset without one.

If the card is missing, full, read-only, corrupt, or removed during a write,
tell the user memory could not be saved and keep voice and TV control usable.
Do not claim unsaved conversation was recorded. Avoid destructive repair.
The card holds readable conversation text unless encryption is added.

## Realtime and ordering

Assemble each Realtime response input from the stored user and assistant
messages followed by the current question. Capture the final
response.output_audio_transcript.done event from the same response. Keep the
prepared connection and local wake-word gate. Local TV commands continue to
execute locally and their confirmed results become transcript records.

The bridge may stream audio while collecting the final transcript, but the
ESP32 must report whether the reply finished, was interrupted, or failed.
An interrupted reply must not be stored as though all of it was heard. If
only the complete transcript is available, mark the response interrupted
instead of inventing an exact spoken prefix. A reset warning is a distinct
playback transaction with durable pending and played states.

Serialize updates for one device. Use bounded queues and preserve microphone,
speaker buffering, the light visualizer, Samsung commands and the XDIS alert.
Card errors must not make the wake service unresponsive.

## Verification before enabling

- Confirm card detection and mounting without modifying existing files. Test
  removal and reinsertion.
- Ask Sarah to remember a fact, ask for it later, then restart the board and
  laptop and ask again. Inspect the card for both transcript roles.
- Use a small test budget to check warning, interrupted warning, restart during
  warning, successful reset, and retention of the old transcript.
- Test write failure, full card, duplicate retries, a partially written record
  or head, and a disconnected USB cable.
- Confirm TV control, XDIS red alert, ready/busy lights, smooth playback, and
  response latency with memory enabled.
