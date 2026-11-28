// aiqd: rkaiq 3A daemon for a single rkisp camera, with a live control socket.
// Replaces rkaiq_3A_server (same init/start/stop loop, based on Rockchip's
// rkaiq_3A_server.cpp) and adds /run/aiqd/aiqd.sock: one text command per
// datagram, reply "ok" or "err <reason>".
//   brightness|contrast|saturation|hue <0-255>
//   wb auto
//   wb manual <rgain> <bgain>        (0.5-4.0, green gains fixed at 1.0)
//   mirrorflip <0|1> <0|1>           (sensor readout; both = 180 degree rotation)
//   night <0|1>                      (1: IR-cut filter out + black and white; 0: day)
// IR-cut: module pin 5 -> Zero 3W CSI pin 18 (CIF_CLKOUT) = GPIO4_C0; high = filter in.
// The filter is set to day at startup unless /etc/aiqd.conf says otherwise.
// At startup the commands in /etc/aiqd.conf (one per line) are loaded; they and
// all later commands are (re)applied on every stream start.
// Build on the board (needs camera-engine-rkaiq for headers + librkaiq):
//   g++ -O2 -Wall -std=c++17 $(find /usr/include/rkaiq -type d | sed 's/^/-I/') aiqd.cpp -o aiqd -lrkaiq -lpthread
#include <errno.h>
#include <fcntl.h>
#include <grp.h>
#include <linux/gpio.h>
#include <linux/videodev2.h>
#include <pthread.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <unistd.h>

#include "uAPI2/rk_aiq_user_api2_imgproc.h"
#include "uAPI2/rk_aiq_user_api2_sysctl.h"

#define IQ_PATH "/etc/iqfiles/"
#define SOCK_PATH "/run/aiqd/aiqd.sock"
#define CONF_PATH "/etc/aiqd.conf"
#define EV_STREAM_START (V4L2_EVENT_PRIVATE_START + 1)
#define EV_STREAM_STOP (V4L2_EVENT_PRIVATE_START + 2)
#define IR_CHIP_LABEL "gpio4"  // GPIO4_C0 = bank 4, line 16
#define IR_LINE 16

static rk_aiq_sys_ctx_t* ctx;
static pthread_mutex_t lock = PTHREAD_MUTEX_INITIALIZER;  // ctx calls vs start/stop

// Last values set over the socket; -1 = never set. Re-applied after each stream start.
static int cproc[4] = {-1, -1, -1, -1};
static const char* cproc_names[4] = {"brightness", "contrast", "saturation", "hue"};
static int wb_manual = -1;
static float wb_r, wb_b;
static int mirror = -1, flip;
static int night = -1;
static int ir_fd = -1;  // held GPIO line request; keeps the IR-cut level while aiqd runs
static bool running;  // 3A started; before that, commands only record state

static int set_cproc(int i, unsigned v) {
    switch (i) {
        case 0: return rk_aiq_uapi2_setBrightness(ctx, v);
        case 1: return rk_aiq_uapi2_setContrast(ctx, v);
        case 2: return rk_aiq_uapi2_setSaturation(ctx, night == 1 ? 0 : v);  // night = grey
        default: return rk_aiq_uapi2_setHue(ctx, v);
    }
}

static int set_wb(void) {
    if (!wb_manual) return rk_aiq_uapi2_setWBMode(ctx, OP_AUTO);
    rk_aiq_wb_gain_t g = {wb_r, 1.0f, 1.0f, wb_b};
    int r = rk_aiq_uapi2_setWBMode(ctx, OP_MANUAL);
    return r ? r : rk_aiq_uapi2_setMWBGain(ctx, &g);
}

static int set_mf(void) { return rk_aiq_uapi2_setMirrorFlip(ctx, mirror, flip, 0); }

// Request the IR-cut line as an output, initially high (filter in = day).
static void ir_init(void) {
    for (int i = 0; i < 16 && ir_fd < 0; i++) {
        char dev[32];
        snprintf(dev, sizeof(dev), "/dev/gpiochip%d", i);
        int fd = open(dev, O_RDWR);
        if (fd < 0) continue;
        struct gpiochip_info info = {};
        if (!ioctl(fd, GPIO_GET_CHIPINFO_IOCTL, &info) && !strcmp(info.label, IR_CHIP_LABEL)) {
            struct gpio_v2_line_request req = {};
            req.offsets[0] = IR_LINE;
            req.num_lines = 1;
            req.config.flags = GPIO_V2_LINE_FLAG_OUTPUT;
            req.config.num_attrs = 1;
            req.config.attrs[0].attr.id = GPIO_V2_LINE_ATTR_ID_OUTPUT_VALUES;
            req.config.attrs[0].attr.values = 1;
            req.config.attrs[0].mask = 1;
            strcpy(req.consumer, "aiqd-ircut");
            if (!ioctl(fd, GPIO_V2_GET_LINE_IOCTL, &req)) ir_fd = req.fd;
            else fprintf(stderr, "ERR: IR-cut line request: %s\n", strerror(errno));
        }
        close(fd);
    }
    if (ir_fd < 0) fprintf(stderr, "ERR: IR-cut GPIO (%s line %d) not available\n", IR_CHIP_LABEL, IR_LINE);
}

static int set_night(void) {
    struct gpio_v2_line_values v = {};
    v.bits = night ? 0 : 1;  // low = filter out
    v.mask = 1;
    int r = ir_fd < 0 ? -1 : ioctl(ir_fd, GPIO_V2_LINE_SET_VALUES_IOCTL, &v);
    if (running) {
        // remember the day saturation before forcing grey, so day mode can restore it
        unsigned s = 128;
        if (cproc[2] < 0 && !rk_aiq_uapi2_getSaturation(ctx, &s)) cproc[2] = s;
        r |= set_cproc(2, cproc[2] >= 0 ? cproc[2] : 128);
    }
    return r;
}

static void reapply(void) {
    for (int i = 0; i < 4; i++)
        if (cproc[i] >= 0) set_cproc(i, cproc[i]);
    if (wb_manual >= 0) set_wb();
    if (mirror >= 0) set_mf();
    if (night >= 0) set_night();
}

// Parse one command (untrusted input from the socket or conf file), record it, and
// apply it if 3A is running. Returns 0 on success; writes the reply into out.
static int handle(const char* cmd, char* out, size_t n) {
    char word[16] = "", arg[16] = "";
    float a = 0, b = 0;
    int fields = sscanf(cmd, "%15s %15s %f %f", word, arg, &a, &b);
    int r = 0;
    pthread_mutex_lock(&lock);
    int ci = -1;
    for (int i = 0; i < 4; i++)
        if (!strcmp(word, cproc_names[i])) ci = i;
    if (ci >= 0) {
        char* end;
        long v = strtol(arg, &end, 10);
        if (fields != 2 || *end || v < 0 || v > 255) {
            snprintf(out, n, "err %s needs 0-255", word);
            goto fail;
        }
        cproc[ci] = v;
        if (running) r = set_cproc(ci, v);
    } else if (!strcmp(word, "wb")) {
        if (fields == 2 && !strcmp(arg, "auto")) {
            wb_manual = 0;
        } else if (fields == 4 && !strcmp(arg, "manual") && a >= 0.5f && a <= 4.0f && b >= 0.5f && b <= 4.0f) {
            wb_manual = 1, wb_r = a, wb_b = b;
        } else {
            snprintf(out, n, "err usage: wb auto | wb manual <r 0.5-4> <b 0.5-4>");
            goto fail;
        }
        if (running) r = set_wb();
    } else if (!strcmp(word, "mirrorflip")) {
        if (fields != 3 || (strcmp(arg, "0") && strcmp(arg, "1")) || (a != 0 && a != 1)) {
            snprintf(out, n, "err usage: mirrorflip <0|1> <0|1>");
            goto fail;
        }
        mirror = arg[0] == '1', flip = (int)a;
        if (running) r = set_mf();
    } else if (!strcmp(word, "night")) {
        if (fields != 2 || (strcmp(arg, "0") && strcmp(arg, "1"))) {
            snprintf(out, n, "err usage: night <0|1>");
            goto fail;
        }
        night = arg[0] == '1';
        r = set_night();  // GPIO moves now; the grey part waits for 3A if not running
    } else {
        snprintf(out, n, "err unknown command");
        goto fail;
    }
    pthread_mutex_unlock(&lock);
    snprintf(out, n, r ? "err rkaiq returned %d" : "ok", r);
    return r;
fail:
    pthread_mutex_unlock(&lock);
    return -1;
}

static void load_conf(void) {
    FILE* f = fopen(CONF_PATH, "r");
    if (!f) return;
    char line[128], out[96];
    while (fgets(line, sizeof(line), f)) {
        line[strcspn(line, "\r\n")] = 0;
        if (!line[0] || line[0] == '#') continue;
        if (handle(line, out, sizeof(out))) fprintf(stderr, "%s: '%s': %s\n", CONF_PATH, line, out);
    }
    fclose(f);
}

static void* control_thread(void*) {
    int fd = socket(AF_UNIX, SOCK_DGRAM, 0);
    struct sockaddr_un addr = {};
    addr.sun_family = AF_UNIX;
    strncpy(addr.sun_path, SOCK_PATH, sizeof(addr.sun_path) - 1);
    unlink(SOCK_PATH);
    if (fd < 0 || bind(fd, (struct sockaddr*)&addr, sizeof(addr))) {
        fprintf(stderr, "ERR: control socket %s: %s\n", SOCK_PATH, strerror(errno));
        return NULL;
    }
    struct group* g = getgrnam("video");  // web page runs as a video-group user
    if (g && chown(SOCK_PATH, 0, g->gr_gid)) perror("chown socket");
    chmod(SOCK_PATH, 0660);
    printf("control socket %s ready\n", SOCK_PATH);
    for (;;) {
        char buf[128], out[96];
        struct sockaddr_un from;
        socklen_t flen = sizeof(from);
        ssize_t len = recvfrom(fd, buf, sizeof(buf) - 1, 0, (struct sockaddr*)&from, &flen);
        if (len <= 0) continue;
        buf[len] = 0;
        handle(buf, out, sizeof(out));
        if (flen > sizeof(sa_family_t)) sendto(fd, out, strlen(out), 0, (struct sockaddr*)&from, flen);
    }
}

// Find /dev/videoN whose V4L2 name matches (single camera, so no media-graph walk needed).
static int find_video(const char* name, char* dev, size_t n) {
    for (int i = 0; i < 64; i++) {
        char path[64], buf[64] = "";
        snprintf(path, sizeof(path), "/sys/class/video4linux/video%d/name", i);
        FILE* f = fopen(path, "r");
        if (!f) continue;
        if (!fgets(buf, sizeof(buf), f)) buf[0] = 0;
        fclose(f);
        buf[strcspn(buf, "\n")] = 0;
        if (!strcmp(buf, name)) return snprintf(dev, n, "/dev/video%d", i), 0;
    }
    return -1;
}

static void wait_event(int fd, unsigned type) {
    struct v4l2_event ev;
    for (;;) {  // DQEVENT blocks; poll() can't wait before stream on (see upstream server)
        memset(&ev, 0, sizeof(ev));
        if (ioctl(fd, VIDIOC_DQEVENT, &ev) == 0 && ev.type == type) return;
    }
}

int main() {
    setlinebuf(stdout);
    char mainpath[32], params[32];
    if (find_video("rkisp_mainpath", mainpath, sizeof(mainpath)) ||
        find_video("rkisp-input-params", params, sizeof(params))) {
        fprintf(stderr, "ERR: rkisp video nodes not found\n");
        return 1;
    }
    const char* sensor = rk_aiq_uapi2_sysctl_getBindedSnsEntNmByVd(mainpath);
    if (!sensor || !*sensor) {
        fprintf(stderr, "ERR: no sensor bound to %s\n", mainpath);
        return 1;
    }
    printf("mainpath %s, params %s, sensor '%s'\n", mainpath, params, sensor);

    int fd = open(params, O_RDWR);
    if (fd < 0) {
        fprintf(stderr, "ERR: open %s: %s\n", params, strerror(errno));
        return 1;
    }
    ctx = rk_aiq_uapi2_sysctl_init(sensor, IQ_PATH, NULL, NULL);
    if (!ctx) {
        fprintf(stderr, "ERR: rkaiq init failed (IQ file?)\n");
        return 1;
    }
    rk_aiq_uapi2_sysctl_setListenStrmStatus(ctx, false);  // we listen for stream events ourselves
    // Upstream passes these fixed sizes too; rkaiq takes the real size from the sensor.
    if (rk_aiq_uapi2_sysctl_prepare(ctx, 2688, 1520, RK_AIQ_WORKING_MODE_NORMAL)) {
        fprintf(stderr, "ERR: rkaiq prepare failed\n");
        return 1;
    }
    static const unsigned events[] = {EV_STREAM_START, EV_STREAM_STOP};
    for (unsigned type : events) {
        struct v4l2_event_subscription sub = {};
        sub.type = type;
        if (ioctl(fd, VIDIOC_SUBSCRIBE_EVENT, &sub)) {
            fprintf(stderr, "ERR: subscribe event %u: %s\n", type, strerror(errno));
            return 1;
        }
    }
    ir_init();
    load_conf();
    pthread_t t;
    pthread_create(&t, NULL, control_thread, NULL);

    for (;;) {
        wait_event(fd, EV_STREAM_START);
        pthread_mutex_lock(&lock);
        rk_aiq_uapi2_sysctl_start(ctx);
        running = true;
        reapply();
        pthread_mutex_unlock(&lock);
        printf("stream start: 3A running\n");
        wait_event(fd, EV_STREAM_STOP);
        pthread_mutex_lock(&lock);
        running = false;
        rk_aiq_uapi2_sysctl_stop(ctx, false);
        pthread_mutex_unlock(&lock);
        printf("stream stop: 3A stopped\n");
    }
}
