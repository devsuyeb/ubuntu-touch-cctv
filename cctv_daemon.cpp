#include <hybris/camera/camera_compatibility_layer.h>
#include <hybris/camera/camera_compatibility_layer_capabilities.h>
#include <EGL/egl.h>
#include <GLES2/gl2.h>
#include <atomic>
#include <cmath>
#include <condition_variable>
#include <csignal>
#include <cstdio>
#include <jpeglib.h>
#include <cstdlib>
#include <cstring>
#include <ctime>
#include <deque>
#include <fstream>
#include <mutex>
#include <string>
#include <sys/stat.h>
#include <thread>
#include <unistd.h>
#include <vector>

static constexpr int WIDTH = 1920;
static constexpr int HEIGHT = 1080;
static constexpr size_t Y_SIZE = WIDTH * HEIGHT;
static constexpr size_t FRAME_SIZE = WIDTH * HEIGHT * 3 / 2;
static constexpr int PRE_BUFFER_FRAMES = 30;
static constexpr int MOTION_STEP = 16;
static constexpr int PIXEL_DIFF_THRESH = 25;

enum RecState { STATE_IDLE = 0, STATE_RECORDING = 1 };

static std::atomic<bool> running{true};
static std::atomic<bool> needs_update{false};
static std::atomic<bool> snap_requested{false};
static std::atomic<bool> reload_cfg{false};
static std::atomic<int> chunk_seconds{30};                    // 30s wall-clock chunks
static std::atomic<int> alert_cooldown_sec{600};              // 10m alert cooldown
static std::atomic<double> motion_ratio_thresh{0.025};
static std::atomic<int> camera_id{0};
static std::atomic<bool> flash_on{false};
static std::atomic<int> rotation_deg{0};
static std::atomic<time_t> last_frame_time{0};
static CameraControl* g_cam = nullptr;

// Pre-buffer & motion state
static std::mutex rec_mtx;
static std::condition_variable rec_cv;
static std::vector<std::vector<uint8_t>> ring_buf(PRE_BUFFER_FRAMES, std::vector<uint8_t>(FRAME_SIZE));
static int ring_head = 0;
static int ring_count = 0;
static std::vector<uint8_t> cur_sample;
static std::vector<uint8_t> prev_sample;
static RecState rec_state = STATE_IDLE;
static time_t chunk_start_time = 0;
static bool motion_during_extended = false;
static int idle_skip = 0;

struct RecItem {
    std::vector<uint8_t> frame;
    bool open_new = false;
    bool close_cur = false;
    std::string clip_path;
    std::string notify_path;
};
static std::deque<RecItem> rec_queue;

// Single-slot live frame buffer (drops old frames if encoder is busy -> zero lag)
static std::mutex live_mtx;
static std::condition_variable live_cv;
static std::vector<uint8_t> live_slot(FRAME_SIZE);
static bool live_has_frame = false;

void handle_sig(int) { running = false; rec_cv.notify_all(); live_cv.notify_all(); }
void handle_usr1(int) { snap_requested = true; }
void handle_hup(int) { reload_cfg = true; }

static void load_config() {
    std::ifstream f("/home/phablet/cam/config.json");
    if (!f) return;
    std::string s((std::istreambuf_iterator<char>(f)), std::istreambuf_iterator<char>());
    if (s.find("\"high\"") != std::string::npos) motion_ratio_thresh = 0.010;
    else if (s.find("\"low\"") != std::string::npos) motion_ratio_thresh = 0.050;
    else motion_ratio_thresh = 0.025;

    auto pos = s.find("\"clip_seconds\"");
    if (pos != std::string::npos) {
        auto colon = s.find(':', pos);
        if (colon != std::string::npos) {
            int sec = std::atoi(s.c_str() + colon + 1);
            if (sec >= 5 && sec <= 120) chunk_seconds = sec;
        }
    }
    auto apos = s.find("\"alert_cooldown_seconds\"");
    if (apos != std::string::npos) {
        auto colon = s.find(':', apos);
        if (colon != std::string::npos) {
            int cd = std::atoi(s.c_str() + colon + 1);
            if (cd >= 0 && cd <= 3600) alert_cooldown_sec = cd;
        }
    }
    auto cpos = s.find("\"camera_id\"");
    if (cpos != std::string::npos) {
        auto colon = s.find(':', cpos);
        if (colon != std::string::npos) camera_id = std::atoi(s.c_str() + colon + 1);
    }
    auto rpos = s.find("\"rotation\"");
    if (rpos != std::string::npos) {
        auto colon = s.find(':', rpos);
        if (colon != std::string::npos) {
            int r = std::atoi(s.c_str() + colon + 1);
            if (r == 0 || r == 90 || r == 180 || r == 270) rotation_deg = r;
        }
    }
    flash_on = (s.find("\"flash_on\": true") != std::string::npos || s.find("\"flash_on\":true") != std::string::npos);
    if (g_cam) {
        android_camera_set_flash_mode(g_cam, flash_on.load() ? FLASH_MODE_TORCH : FLASH_MODE_OFF);
    }
}

static std::string vf_filter(int w, int h) {
    int rot = rotation_deg.load();
    char buf[128];
    if (rot == 90) snprintf(buf, sizeof(buf), "-vf scale=%d:%d,transpose=1 ", w, h);
    else if (rot == 180) snprintf(buf, sizeof(buf), "-vf scale=%d:%d,hflip,vflip ", w, h);
    else if (rot == 270) snprintf(buf, sizeof(buf), "-vf scale=%d:%d,transpose=2 ", w, h);
    else snprintf(buf, sizeof(buf), "-vf scale=%d:%d ", w, h);
    return std::string(buf);
}

static void save_jpeg(const uint8_t* nv21, const char* tmp_path, const char* out_path, int quality = 75) {
    constexpr int LW = 640, LH = 360;
    const uint8_t* y_plane = nv21;
    const uint8_t* uv_plane = nv21 + Y_SIZE;
    std::vector<uint8_t> rgb(LW * LH * 3);
    for (int ly = 0; ly < LH; ++ly) {
        int sy = ly * 3;
        const uint8_t* y_row = y_plane + sy * WIDTH;
        const uint8_t* uv_row = uv_plane + (sy / 2) * WIDTH;
        uint8_t* out = rgb.data() + ly * LW * 3;
        for (int lx = 0; lx < LW; ++lx) {
            int sx = lx * 3;
            int y = y_row[sx], uv_idx = (sx & ~1);
            int v = uv_row[uv_idx] - 128, u = uv_row[uv_idx + 1] - 128;
            int r = y + ((359 * v) >> 8);
            int g = y - ((88 * u + 183 * v) >> 8);
            int b = y + ((454 * u) >> 8);
            out[0] = r < 0 ? 0 : (r > 255 ? 255 : r);
            out[1] = g < 0 ? 0 : (g > 255 ? 255 : g);
            out[2] = b < 0 ? 0 : (b > 255 ? 255 : b);
            out += 3;
        }
    }
    int rot = rotation_deg.load();
    int out_w = (rot == 90 || rot == 270) ? LH : LW;
    int out_h = (rot == 90 || rot == 270) ? LW : LH;
    std::vector<uint8_t> final_rgb;
    if (rot == 0) final_rgb = std::move(rgb);
    else {
        final_rgb.resize(out_w * out_h * 3);
        for (int y = 0; y < LH; ++y) {
            for (int x = 0; x < LW; ++x) {
                int nx = x, ny = y;
                if (rot == 90) { nx = LH - 1 - y; ny = x; }
                else if (rot == 180) { nx = LW - 1 - x; ny = LH - 1 - y; }
                else if (rot == 270) { nx = y; ny = LW - 1 - x; }
                const uint8_t* src = &rgb[(y * LW + x) * 3];
                uint8_t* dst = &final_rgb[(ny * out_w + nx) * 3];
                dst[0] = src[0]; dst[1] = src[1]; dst[2] = src[2];
            }
        }
    }
    FILE* fp = fopen(tmp_path, "wb");
    if (!fp) return;
    struct jpeg_compress_struct cinfo;
    struct jpeg_error_mgr jerr;
    cinfo.err = jpeg_std_error(&jerr);
    jpeg_create_compress(&cinfo);
    jpeg_stdio_dest(&cinfo, fp);
    cinfo.image_width = out_w; cinfo.image_height = out_h;
    cinfo.input_components = 3; cinfo.in_color_space = JCS_RGB;
    jpeg_set_defaults(&cinfo);
    jpeg_set_quality(&cinfo, quality, TRUE);
    jpeg_start_compress(&cinfo, TRUE);
    while (cinfo.next_scanline < cinfo.image_height) {
        JSAMPROW row_ptr[1] = { final_rgb.data() + cinfo.next_scanline * out_w * 3 };
        jpeg_write_scanlines(&cinfo, row_ptr, 1);
    }
    jpeg_finish_compress(&cinfo);
    jpeg_destroy_compress(&cinfo);
    fclose(fp);
    rename(tmp_path, out_path);
}

static void sample_y_into(const uint8_t* y_plane, std::vector<uint8_t>& s) {
    s.clear();
    for (int y = 0; y < HEIGHT; y += MOTION_STEP) {
        const uint8_t* row = y_plane + y * WIDTH;
        for (int x = 0; x < WIDTH; x += MOTION_STEP) s.push_back(row[x]);
    }
}

static bool detect_motion(const std::vector<uint8_t>& cur) {
    if (prev_sample.size() != cur.size()) {
        prev_sample = cur;
        return false;
    }
    size_t changed = 0;
    for (size_t i = 0; i < cur.size(); ++i) {
        if (std::abs((int)cur[i] - (int)prev_sample[i]) > PIXEL_DIFF_THRESH) ++changed;
    }
    prev_sample = cur;
    return ((double)changed / (double)cur.size()) >= motion_ratio_thresh.load();
}

static std::string make_clip_path(const char* prefix) {
    time_t now = time(nullptr);
    struct tm tm_now;
    localtime_r(&now, &tm_now);
    char buf[128];
    snprintf(buf, sizeof(buf),
             "/home/phablet/cam/clips/%s_%04d%02d%02d_%02d%02d%02d.mp4",
             prefix,
             tm_now.tm_year + 1900, tm_now.tm_mon + 1, tm_now.tm_mday,
             tm_now.tm_hour, tm_now.tm_min, tm_now.tm_sec);
    return std::string(buf);
}

static void rec_thread_fn() {
    FILE* pipe = nullptr;
    while (running.load()) {
        RecItem item;
        {
            std::unique_lock<std::mutex> lk(rec_mtx);
            rec_cv.wait(lk, [] { return !rec_queue.empty() || !running.load(); });
            if (!running.load() && rec_queue.empty()) break;
            item = std::move(rec_queue.front());
            rec_queue.pop_front();
        }
        if (item.open_new) {
            if (pipe) pclose(pipe);
            std::string cmd =
                "ffmpeg -y -loglevel error "
                "-use_wallclock_as_timestamps 1 -thread_queue_size 64 -f rawvideo -pix_fmt nv21 -s 1920x1080 -i - "
                "-thread_queue_size 64 -f pulse -i source.droid " +
                vf_filter(1280, 720) +
                "-c:v libx264 -preset ultrafast -crf 28 -pix_fmt yuv420p "
                "-c:a aac -b:a 64k -shortest \"" + item.clip_path + "\"";
            pipe = popen(cmd.c_str(), "w");
        }
        if (!item.frame.empty() && pipe) {
            fwrite(item.frame.data(), 1, item.frame.size(), pipe);
        }
        if (item.close_cur && pipe) {
            pclose(pipe);
            pipe = nullptr;
            if (!item.notify_path.empty()) {
                std::string np = item.notify_path;
                std::thread([np]() {
                    std::string cmd = "python3 /home/phablet/cam/notify.py \"" + np + "\"";
                    (void)system(cmd.c_str());
                }).detach();
            }
        }
    }
    if (pipe) pclose(pipe);
}

static bool live_is_active() {
    struct stat st;
    if (stat("/dev/shm/cctv_live_active", &st) != 0) return false;
    return (time(nullptr) - st.st_mtime) <= 5;
}

static void live_thread_fn() {
    std::vector<uint8_t> buf(FRAME_SIZE);
    while (running.load()) {
        {
            std::unique_lock<std::mutex> lk(live_mtx);
            live_cv.wait(lk, [] { return live_has_frame || !running.load(); });
            if (!running.load()) break;
            buf.swap(live_slot);
            live_has_frame = false;
        }
        if (live_is_active()) {
            save_jpeg(buf.data(), "/dev/shm/cctv_live.tmp.jpg", "/dev/shm/cctv_live.jpg", 70);
        }
    }
}

void on_error(void*) { printf("Camera error callback!\n"); }
void on_tex_update(void*) { needs_update = true; }

void on_preview(void* data, uint32_t data_size, void*) {
    if (!running.load() || data_size != FRAME_SIZE) return;
    last_frame_time = time(nullptr);
    const uint8_t* bytes = static_cast<const uint8_t*>(data);

    if (snap_requested.exchange(false)) {
        save_jpeg(bytes, "/tmp/cctv_snap.tmp.jpg", "/tmp/cctv_snap.jpg", 85);
    }

    // Push latest frame to live stream (single-slot overwrite -> zero lag)
    {
        std::lock_guard<std::mutex> lk(live_mtx);
        memcpy(live_slot.data(), bytes, FRAME_SIZE);
        live_has_frame = true;
    }
    live_cv.notify_one();

    // Non-blocking recording queue
    std::lock_guard<std::mutex> lock(rec_mtx);
    auto push_frame = [&](bool open_new, bool close_cur, const std::string& cp, const std::string& np, const uint8_t* ptr) {
        if (rec_queue.size() >= 60) return;  // drop rather than stall HAL
        RecItem item;
        item.open_new = open_new;
        item.close_cur = close_cur;
        item.clip_path = cp;
        item.notify_path = np;
        if (ptr) item.frame.assign(ptr, ptr + FRAME_SIZE);
        rec_queue.push_back(std::move(item));
    };

    static std::string active_clip;
    static bool send_this_chunk = false;
    static int quiet_chunks = 0;
    static time_t last_alert_time = 0;
    time_t now = time(nullptr);

    if (rec_state == STATE_RECORDING) {
        if (++idle_skip >= 3) {
            idle_skip = 0;
            sample_y_into(bytes, cur_sample);
            if (detect_motion(cur_sample)) motion_during_extended = true;
        }
        bool done = (now - chunk_start_time >= chunk_seconds.load());
        push_frame(false, done, "", (done && send_this_chunk) ? active_clip : "", bytes);
        if (done) {
            if (motion_during_extended || quiet_chunks < 1) {
                quiet_chunks = motion_during_extended ? 0 : (quiet_chunks + 1);
                active_clip = make_clip_path("event");
                push_frame(true, false, active_clip, "", nullptr);
                chunk_start_time = now;
                motion_during_extended = false;
                send_this_chunk = false;
            } else {
                rec_state = STATE_IDLE;
            }
        }
        rec_cv.notify_one();
        return;
    }

    // STATE_IDLE
    memcpy(ring_buf[ring_head].data(), bytes, FRAME_SIZE);
    ring_head = (ring_head + 1) % PRE_BUFFER_FRAMES;
    if (ring_count < PRE_BUFFER_FRAMES) ++ring_count;

    if (++idle_skip < 3) return;
    idle_skip = 0;

    sample_y_into(bytes, cur_sample);
    if (detect_motion(cur_sample)) {
        bool allow_alert = (now - last_alert_time >= alert_cooldown_sec.load());
        if (allow_alert) {
            last_alert_time = now;
            std::thread([]() {
                (void)system("python3 /home/phablet/cam/notify.py --alert");
            }).detach();
        }
        active_clip = make_clip_path(allow_alert ? "alert" : "event");
        int start = (ring_head - ring_count + PRE_BUFFER_FRAMES) % PRE_BUFFER_FRAMES;
        for (int i = 0; i < ring_count; ++i) {
            int idx = (start + i) % PRE_BUFFER_FRAMES;
            push_frame(i == 0, false, i == 0 ? active_clip : "", "", ring_buf[idx].data());
        }
        ring_count = 0;
        ring_head = 0;
        rec_state = STATE_RECORDING;
        chunk_start_time = now;
        motion_during_extended = false;
        quiet_chunks = 0;
        send_this_chunk = allow_alert;
        rec_cv.notify_one();
    }
}

int main() {
    signal(SIGINT, handle_sig);
    signal(SIGTERM, handle_sig);
    signal(SIGPIPE, SIG_IGN);
    signal(SIGUSR1, handle_usr1);
    signal(SIGHUP, handle_hup);
    load_config();

    EGLDisplay dpy = eglGetDisplay(EGL_DEFAULT_DISPLAY);
    if (dpy == EGL_NO_DISPLAY || !eglInitialize(dpy, nullptr, nullptr)) return 1;

    EGLint cfg_attr[] = {
        EGL_SURFACE_TYPE, EGL_PBUFFER_BIT,
        EGL_RENDERABLE_TYPE, EGL_OPENGL_ES2_BIT,
        EGL_RED_SIZE, 8, EGL_GREEN_SIZE, 8, EGL_BLUE_SIZE, 8, EGL_NONE
    };
    EGLConfig cfg;
    EGLint num_cfg = 0;
    eglChooseConfig(dpy, cfg_attr, &cfg, 1, &num_cfg);
    EGLint pb_attr[] = { EGL_WIDTH, 64, EGL_HEIGHT, 64, EGL_NONE };
    EGLSurface surf = eglCreatePbufferSurface(dpy, cfg, pb_attr);
    EGLint ctx_attr[] = { EGL_CONTEXT_CLIENT_VERSION, 2, EGL_NONE };
    EGLContext ctx = eglCreateContext(dpy, cfg, EGL_NO_CONTEXT, ctx_attr);
    eglMakeCurrent(dpy, surf, surf, ctx);

    GLuint tex = 0;
    glGenTextures(1, &tex);

    CameraControlListener listener;
    memset(&listener, 0, sizeof(listener));
    listener.on_msg_error_cb = on_error;
    listener.on_preview_frame_cb = on_preview;
    listener.on_preview_texture_needs_update_cb = on_tex_update;

    CameraControl* cam = android_camera_connect_by_id(camera_id.load(), &listener);
    if (!cam) return 1;
    g_cam = cam;
    if (flash_on.load()) android_camera_set_flash_mode(cam, FLASH_MODE_TORCH);

    std::thread rec_thr(rec_thread_fn);
    std::thread live_thr(live_thread_fn);

    android_camera_set_preview_texture(cam, tex);
    android_camera_set_preview_callback_mode(cam, PREVIEW_CALLBACK_ENABLED);
    android_camera_start_preview(cam);

    last_frame_time = time(nullptr);
    while (running.load()) {
        if (reload_cfg.exchange(false)) load_config();
        if (needs_update.exchange(false)) android_camera_update_preview_texture(cam);
        if (time(nullptr) - last_frame_time.load() > 15) {
            printf("Camera freeze detected (>15s no frame), exiting...\n");
            fflush(stdout);
            _exit(1);
        }
        usleep(10000);
    }

    android_camera_stop_preview(cam);
    android_camera_disconnect(cam);
    rec_cv.notify_all();
    live_cv.notify_all();
    rec_thr.join();
    live_thr.join();
    eglDestroyContext(dpy, ctx);
    eglDestroySurface(dpy, surf);
    eglTerminate(dpy);
    return 0;
}
