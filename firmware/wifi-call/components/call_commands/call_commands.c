#include "call_commands.h"
#include "esp_afe_sr_models.h"
#include "esp_mn_models.h"
#include "esp_mn_speech_commands.h"
#include "model_path.h"
#include "esp_log.h"

static const esp_afe_sr_iface_t *afe;
static esp_afe_sr_data_t *audio;
static esp_mn_iface_t *mn;
static model_iface_data_t *model;
static unsigned speech_frames, quiet_frames;

esp_err_t call_commands_init(void)
{
    srmodel_list_t *models = esp_srmodel_init("model");
    char *name = models ? esp_srmodel_filter(models, ESP_MN_PREFIX, ESP_MN_ENGLISH) : NULL;
    mn = name ? esp_mn_handle_from_name(name) : NULL;
    model = mn ? mn->create(name, 20000) : NULL;
    if (!model || mn->get_samp_chunksize(model) != CALL_FRAME ||
        esp_mn_commands_alloc(mn, model) != ESP_OK ||
        esp_mn_commands_phoneme_add(CALL_START, "sarah start call", "SfRc STnRT KeL") != ESP_OK ||
        esp_mn_commands_phoneme_add(CALL_END, "sarah end call", "SfRc fND KeL") != ESP_OK ||
        esp_mn_commands_update() != NULL) return ESP_FAIL;
    mn->set_det_threshold(model, 0.15f);
    afe_config_t *config = afe_config_init("M", models, AFE_TYPE_SR, AFE_MODE_HIGH_PERF);
    if (!config) return ESP_ERR_NO_MEM;
    config->wakenet_init = false;
    config->aec_init = false;
    config->ns_init = false;
    config->vad_init = true;
    config->agc_init = false;
    config->afe_perferred_core = 0;
    config->vad_min_noise_ms = 360;
    afe = esp_afe_handle_from_config(config);
    audio = afe ? afe->create_from_config(config) : NULL;
    afe_config_free(config);
    if (!audio || afe->get_feed_chunksize(audio) != CALL_FRAME ||
        afe->get_fetch_chunksize(audio) != CALL_FRAME) return ESP_FAIL;
    return ESP_OK;
}

void call_commands_reset(void)
{
    mn->clean(model);
    afe->reset_buffer(audio);
    afe->reset_vad(audio);
    speech_frames = quiet_frames = 0;
}

/* Feed and fetch on the same task. A short read during startup or after
   changing the audio clock must never stop subsequent microphone reads. */
bool call_commands_process(const int16_t *mic, call_frame_t *out)
{
    afe->feed(audio, mic);
    afe_fetch_result_t *frame = afe->fetch_with_delay(audio, pdMS_TO_TICKS(5));
    if (!frame || frame->ret_value == ESP_FAIL || !frame->data ||
        frame->data_size != CALL_FRAME * sizeof(int16_t)) return false;
    out->pcm = frame->data;
    out->speech = frame->vad_state == VAD_SPEECH;
    out->command = CALL_NONE;
    out->loud = frame->data_volume > -47;
    if (out->speech && out->loud) {
        speech_frames++;
        quiet_frames = 0;
    } else if (++quiet_frames > 22) {
        speech_frames = 0;
    }
    esp_mn_state_t state = mn->detect(model, frame->data);
    if (state == ESP_MN_STATE_DETECTED) {
        esp_mn_results_t *r = mn->get_results(model);
        if (r && r->num && speech_frames >= 8) {
            ESP_LOGI("call", "local command %d score %.3f", r->command_id[0], r->prob[0]);
            out->command = r->command_id[0];
        }
        mn->clean(model);
    } else if (state == ESP_MN_STATE_TIMEOUT) {
        mn->clean(model);
    }
    return true;
}
