/*
 * vhsgrab - capture NV12 from the C792 (TC358743 -> rkcif) and
 *   - print picture statistics as JSON lines on stdout (about 10 per second)
 *   - write a half-size BMP preview to <dir>/preview.bmp
 *   - while recording, write raw frames to a FIFO read by ffmpeg
 * Usage: vhsgrab <dir> [trim_percent]   - that percentage of the height is dropped from the bottom
 * Commands on stdin:  "rec <fifo>"  "stop"  "pause"  "unpause"  "quit"
 * Exits when the HDMI signal changes, capture stalls or the supervisor asks; it restarts us.
 */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <glob.h>
#include <linux/i2c-dev.h>
#include <linux/i2c.h>
#include <linux/v4l2-subdev.h>
#include <linux/videodev2.h>
#include <math.h>
#include <poll.h>
#include <pthread.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <time.h>
#include <unistd.h>

#define NBUF 16
#define GX 80
#define GY 45

static int vfd = -1, sfd = -1, W, H, OH, CROP, stride, nbuf;   /* OH: height after the trim */
static int DF = 1;                    /* keep every DF-th frame: a tape is 25 or 30 fps, not 50 or 60 */
static double fps;                    /* what comes in; fps / DF is what is written */
static uint8_t *buf[NBUF];
static size_t buflen[NBUF];

/* frames waiting for the writer; copies > 1 fills in for dropped frames */
static struct { int idx, copies; double t; } q[NBUF];
static int qh, qn, gap;               /* gap: input frames gone by since the last one we kept */
static pthread_mutex_t mu = PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t cv = PTHREAD_COND_INITIALIZER;
static char fifo[256];
static int recording;                 /* 0 idle, 1 recording */
static int paused;                    /* recording, but nothing is written */
static long written, dropped;

/* _exit: exit() would wait for the stdin lock held by the commands thread */
static void die(const char *m)
{
	printf("{\"event\":\"exit\",\"reason\":\"%s\",\"errno\":%d}\n", m, errno);
	fflush(stdout);
	_exit(1);
}
static double now(void) { struct timespec t; clock_gettime(CLOCK_MONOTONIC, &t); return t.tv_sec + t.tv_nsec / 1e9; }

static void requeue(int i)
{
	struct v4l2_plane p = {0};
	struct v4l2_buffer b = { .type = V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE, .memory = V4L2_MEMORY_MMAP,
				 .index = i, .m.planes = &p, .length = 1 };
	if (ioctl(vfd, VIDIOC_QBUF, &b)) die("qbuf");
}

static int i2c_xfer(int fd, uint8_t *w, int wl, uint8_t *r, int rl)
{
	struct i2c_msg m[2] = { { 0x0f, 0, wl, w }, { 0x0f, I2C_M_RD, rl, r } };
	struct i2c_rdwr_ioctl_data d = { m, rl ? 2 : 1 };
	return ioctl(fd, I2C_RDWR, &d);
}

/*
 * Start the bridge's CSI output before the receiver. Otherwise rkcif locks on
 * mid-frame and every frame is rolled vertically by a random amount.
 */
static void prestream(void)
{
	uint8_t r[2], a[] = { 0x00, 0x04 }, mute[] = { 0x85, 0x7f, 0x10 };
	int fd = open("/dev/i2c-2", O_RDWR);
	if (fd < 0) die("open i2c-2");
	if (i2c_xfer(fd, a, 2, r, 2) < 0 || i2c_xfer(fd, mute, 3, NULL, 0) < 0) die("i2c");
	uint8_t c[] = { 0x00, 0x04, r[0] | 3, r[1] };
	if (i2c_xfer(fd, c, 4, NULL, 0) < 0) die("i2c");
	close(fd);
	usleep(200000);
}

static int open_bridge(void)
{
	glob_t g;
	int fd = -1;
	if (glob("/sys/class/video4linux/v4l-subdev*/name", 0, NULL, &g)) return -1;
	for (size_t i = 0; i < g.gl_pathc && fd < 0; i++) {
		char n[128] = "", dev[64];
		int s;
		FILE *f = fopen(g.gl_pathv[i], "r");
		if (!f) continue;
		if (fgets(n, sizeof n, f) && strstr(n, "tc35874") &&
		    sscanf(g.gl_pathv[i], "/sys/class/video4linux/v4l-subdev%d", &s) == 1) {
			snprintf(dev, sizeof dev, "/dev/v4l-subdev%d", s);
			fd = open(dev, O_RDWR);
		}
		fclose(f);
	}
	globfree(&g);
	return fd;
}

static int query(struct v4l2_dv_timings *t)
{
	memset(t, 0, sizeof *t);
	return ioctl(sfd, VIDIOC_SUBDEV_QUERY_DV_TIMINGS, t) || t->bt.width < 320 || t->bt.height < 240 ? -1 : 0;
}

static int write_all(int fd, const uint8_t *p, size_t n)
{
	while (n) {
		ssize_t k = write(fd, p, n);
		if (k < 0) { if (errno == EINTR) continue; return -1; }
		p += k; n -= k;
	}
	return 0;
}

/* Write the frame without its bottom CROP rows; both NV12 planes stay in place, so
 * the common case is two contiguous writes and no copy at all. */
static int write_frame(int fd, const uint8_t *p)
{
	const uint8_t *c = p + (size_t)stride * H;
	if (OH == H && stride == W) return write_all(fd, p, (size_t)W * H * 3 / 2);
	if (stride == W) {
		if (write_all(fd, p, (size_t)W * OH)) return -1;
		return write_all(fd, c, (size_t)W * OH / 2);
	}
	for (int y = 0; y < OH; y++)
		if (write_all(fd, p + (size_t)y * stride, W)) return -1;
	for (int y = 0; y < OH / 2; y++)
		if (write_all(fd, c + (size_t)y * stride, W)) return -1;
	return 0;
}

static void *writer(void *x)
{
	int fd = -1, failed = 0;
	char path[256];
	(void)x;
	for (;;) {
		pthread_mutex_lock(&mu);
		while (!qn && (recording || fd < 0)) {
			if (!recording) failed = 0;
			pthread_cond_wait(&cv, &mu);
		}
		if (!qn) {                          /* stopped and drained */
			pthread_mutex_unlock(&mu);
			close(fd); fd = -1; failed = 0;
			printf("{\"event\":\"rec_closed\",\"written\":%ld,\"dropped\":%ld}\n", written, dropped);
			continue;
		}
		int idx = q[qh].idx, copies = q[qh].copies;
		double ft = q[qh].t;
		qh = (qh + 1) % NBUF; qn--;
		strcpy(path, fifo);
		pthread_mutex_unlock(&mu);

		if (fd < 0 && !failed) {
			for (int i = 0; i < 100 && (fd = open(path, O_WRONLY | O_NONBLOCK | O_CLOEXEC)) < 0; i++)
				usleep(50000);
			if (fd < 0) failed = 1;
			else {
				fcntl(fd, F_SETFL, fcntl(fd, F_GETFL) & ~O_NONBLOCK);
				fcntl(fd, F_SETPIPE_SZ, 1 << 20);
				copies = 1;             /* waiting for ffmpeg is not a drop */
				printf("{\"event\":\"rec_first\",\"t\":%.4f}\n", ft);
				pthread_mutex_lock(&mu); dropped = 0; pthread_mutex_unlock(&mu);
			}
		}
		while (fd >= 0 && !failed && copies--) {
			if (write_frame(fd, buf[idx])) { failed = 1; break; }
			written++;
		}
		requeue(idx);
		if (failed == 1) { printf("{\"event\":\"rec_error\"}\n"); failed = 2; }
	}
	return NULL;
}

/* Sparse grid statistics; see classify() in vhsrec.py for how they are used.
 * rmax/rmed/rrow/rband describe how the change is spread over the rows, which is
 * what tells a VCR's rewind and search apart from ordinary movement. */
static void analyse(const uint8_t *f)
{
	static int prev[GX * GY], have;
	int cur[GX * GY], hy[256] = {0}, n = GX * GY;
	double sy = 0, syy = 0, su = 0, sv = 0, diff = 0;
	double rd[GY], srt[GY], rmax = 0, rmed, thr;
	int changed = 0, rrow = 0, rband = 0;
	const uint8_t *c = f + (size_t)stride * H;
	int y0 = H / 20, y1 = H - H / 20;                     /* skip 5% borders */
	if (CROP > H / 20) y1 = H - CROP;                     /* do not measure rows we trim away */

	for (int j = 0, k = 0; j < GY; j++) {
		int y = (y0 + j * (y1 - y0) / GY) & ~1;
		rd[j] = 0;
		for (int i = 0; i < GX; i++, k++) {
			int x = (W / 20 + i * (W * 9 / 10) / GX) & ~1;
			int v = f[y * stride + x];
			cur[k] = v; hy[v]++;
			sy += v; syy += v * v;
			su += c[y / 2 * stride + x]; sv += c[y / 2 * stride + x + 1];
			if (have) { int d = abs(v - prev[k]); diff += d; rd[j] += d; changed += d > 12; }
		}
	}
	for (int j = 0; j < GY; j++) {
		rd[j] /= GX; srt[j] = rd[j];
		if (rd[j] > rmax) rmax = rd[j], rrow = j;
	}
	for (int a = 1; a < GY; a++) {                         /* 45 values: insertion sort is plenty */
		double v = srt[a];
		int b = a;
		for (; b && srt[b - 1] > v; b--) srt[b] = srt[b - 1];
		srt[b] = v;
	}
	rmed = srt[GY / 2];
	thr = rmed * 4 > 4 ? rmed * 4 : 4;
	for (int j = 0; j < GY; j++) rband += rd[j] > thr;
	int med = 0, acc = 0, flat = 0;
	while (med < 255 && (acc += hy[med]) < n / 2) med++;
	for (int k = 0; k < n; k++) flat += abs(cur[k] - med) <= 10;
	printf("{\"event\":\"stats\",\"y\":%.1f,\"std\":%.2f,\"u\":%.1f,\"v\":%.1f,\"flat\":%.3f,\"diff\":%.3f,\"changed\":%.4f,"
	       "\"rmax\":%.1f,\"rmed\":%.1f,\"rrow\":%d,\"rband\":%d,\"written\":%ld,\"dropped\":%ld}\n",
	       sy / n, sqrt(fmax(0, syy / n - sy / n * sy / n)), su / n, sv / n, (double)flat / n,
	       have ? diff / n : 0, have ? (double)changed / n : 0, rmax, rmed, rrow, rband, written, dropped);
	memcpy(prev, cur, sizeof prev);
	have = 1;
}

static uint8_t clip(int v) { return v < 0 ? 0 : v > 255 ? 255 : v; }

static void preview(const uint8_t *f, const char *dir)
{
	static uint8_t *out;
	int w = W / 2 & ~3, h = OH / 2, sz = 54 + w * h * 3;     /* the preview shows what gets saved */
	char tmp[300], dst[300];
	if (!out) out = malloc(54 + (size_t)w * (H / 2) * 3);
	memset(out, 0, 54);
	out[0] = 'B'; out[1] = 'M'; memcpy(out + 2, &sz, 4); out[10] = 54; out[14] = 40;
	int nh = -h; memcpy(out + 18, &w, 4); memcpy(out + 22, &nh, 4); out[26] = 1; out[28] = 24;
	uint8_t *o = out + 54, ly[4096], lc[4096];
	for (int y = 0; y < h; y++) {
		memcpy(ly, f + (size_t)2 * y * stride, W);
		memcpy(lc, f + (size_t)stride * H + (size_t)y * stride, W);
		for (int x = 0; x < w; x++) {
			int l = 298 * (ly[2 * x] - 16), u = lc[2 * x] - 128, v = lc[2 * x + 1] - 128;
			*o++ = clip((l + 516 * u + 128) >> 8);
			*o++ = clip((l - 100 * u - 208 * v + 128) >> 8);
			*o++ = clip((l + 409 * v + 128) >> 8);
		}
	}
	snprintf(tmp, sizeof tmp, "%s/.preview.tmp", dir); snprintf(dst, sizeof dst, "%s/preview.bmp", dir);
	int fd = open(tmp, O_WRONLY | O_CREAT | O_TRUNC, 0644);
	if (fd < 0) return;
	int bad = write_all(fd, out, sz);
	close(fd);
	if (!bad) rename(tmp, dst);
}

static void *commands(void *x)
{
	char l[300];
	(void)x;
	while (fgets(l, sizeof l, stdin)) {
		l[strcspn(l, "\n")] = 0;
		if (!strcmp(l, "quit")) {                   /* a setting changed: let the supervisor restart us */
			printf("{\"event\":\"exit\",\"reason\":\"restart requested\"}\n");
			fflush(stdout);
			_exit(0);
		}
		pthread_mutex_lock(&mu);
		if (!strncmp(l, "rec ", 4) && !recording) {
			snprintf(fifo, sizeof fifo, "%.255s", l + 4);
			written = dropped = gap = 0; recording = 1; paused = 0;
		} else if (!strcmp(l, "stop")) recording = paused = 0;
		else if (!strcmp(l, "pause")) paused = 1, gap = 0;
		else if (!strcmp(l, "unpause")) paused = 0, gap = 0;
		pthread_cond_signal(&cv);
		pthread_mutex_unlock(&mu);
	}
	_exit(0);                                   /* supervisor went away */
}

int main(int argc, char **argv)
{
	const char *dir = argc > 1 ? argv[1] : "/run/vhs";
	double trim = argc > 2 ? atof(argv[2]) : 0;          /* percent of the height, dropped from the bottom */
	struct v4l2_dv_timings t, t2;
	int type = V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE, bad = 0;

	setvbuf(stdout, NULL, _IOLBF, 0);
	signal(SIGPIPE, SIG_IGN);
	if ((sfd = open_bridge()) < 0) die("no capture chip");
	if (query(&t)) die("no signal");
	usleep(500000);
	if (query(&t2) || t.bt.width != t2.bt.width || t.bt.height != t2.bt.height) die("signal unstable");
	t = t2;
	if (ioctl(sfd, VIDIOC_SUBDEV_S_DV_TIMINGS, &t2)) die("set timings");
	W = t.bt.width; H = t.bt.height;
	if (!(trim > 0)) trim = 0;
	if (trim > 15) trim = 15;
	CROP = (int)(trim * H / 100 + 0.5);
	CROP = (CROP + 1) & ~1;                              /* NV12 and H.264 want an even number of rows */
	if (CROP > H / 2) CROP = H / 2 & ~1;
	OH = H - CROP;
	double hz = (double)t.bt.pixelclock / V4L2_DV_BT_FRAME_WIDTH(&t.bt) / V4L2_DV_BT_FRAME_HEIGHT(&t.bt);
	fps = round(hz);
	/* A 50 or 60 Hz signal carries each picture of a 25 or 30 fps tape twice, and 1080p60 is more than
	 * the encoder can swallow with a moving picture: keep every second frame. */
	DF = fps > 40 ? 2 : 1;

	if ((vfd = open("/dev/video0", O_RDWR | O_NONBLOCK)) < 0) die("open video0");
	struct v4l2_format f = { .type = type };
	f.fmt.pix_mp.width = W; f.fmt.pix_mp.height = H; f.fmt.pix_mp.num_planes = 1;
	f.fmt.pix_mp.pixelformat = V4L2_PIX_FMT_NV12; f.fmt.pix_mp.field = V4L2_FIELD_NONE;
	if (ioctl(vfd, VIDIOC_S_FMT, &f)) die("set format");
	if ((int)f.fmt.pix_mp.width != W || (int)f.fmt.pix_mp.height != H) die("format refused");
	stride = f.fmt.pix_mp.plane_fmt[0].bytesperline;
	struct v4l2_requestbuffers rb = { .count = NBUF, .type = type, .memory = V4L2_MEMORY_MMAP };
	if (ioctl(vfd, VIDIOC_REQBUFS, &rb) || rb.count < 6) die("buffers");
	nbuf = rb.count < NBUF ? rb.count : NBUF;
	for (int i = 0; i < nbuf; i++) {
		struct v4l2_plane p = {0};
		struct v4l2_buffer b = { .type = type, .memory = V4L2_MEMORY_MMAP, .index = i, .m.planes = &p, .length = 1 };
		if (ioctl(vfd, VIDIOC_QUERYBUF, &b)) die("querybuf");
		buflen[i] = p.length;
		buf[i] = mmap(NULL, p.length, PROT_READ, MAP_SHARED, vfd, p.m.mem_offset);
		if (buf[i] == MAP_FAILED) die("mmap");
		requeue(i);
	}
	prestream();
	if (ioctl(vfd, VIDIOC_STREAMON, &type)) die("streamon");
	printf("{\"event\":\"start\",\"width\":%d,\"height\":%d,\"out_height\":%d,\"crop\":%d,\"fps\":%g,"
	       "\"out_fps\":%g,\"stride\":%d,\"buffers\":%d}\n", W, H, OH, CROP, fps, fps / DF, stride, nbuf);

	pthread_t th;
	pthread_create(&th, NULL, writer, NULL);
	pthread_create(&th, NULL, commands, NULL);

	int every = fps / 10 < 1 ? 1 : fps / 10, skip = 10;
	long n = 0;
	uint32_t seq = 0;
	double tcheck = now(), trate = tcheck;
	long nrate = 0;
	for (;;) {
		struct pollfd pf = { vfd, POLLIN, 0 };
		if (poll(&pf, 1, 2000) <= 0) die("capture stalled");
		struct v4l2_plane p = {0};
		struct v4l2_buffer b = { .type = type, .memory = V4L2_MEMORY_MMAP, .m.planes = &p, .length = 1 };
		if (ioctl(vfd, VIDIOC_DQBUF, &b)) { if (errno == EAGAIN) continue; die("dqbuf"); }
		int lost = n ? (int)(b.sequence - seq) - 1 : 0;
		seq = b.sequence; n++; nrate++;
		if (lost < 0 || lost > 300) lost = 0;
		if (skip) { skip--; requeue(b.index); continue; }
		if (n % every == 0) analyse(buf[b.index]);
		if (n % every == every / 2) preview(buf[b.index], dir);

		pthread_mutex_lock(&mu);
		int give = 0;
		if (recording && !paused) {
			gap += lost + 1;                            /* input frames that have gone by */
			if (gap >= DF) {
				int copies = gap / DF;              /* 2: a written frame's worth was missed */
				if (qn < nbuf - 5) {
					q[(qh + qn) % NBUF].idx = b.index; q[(qh + qn) % NBUF].copies = copies;
					q[(qh + qn) % NBUF].t = b.timestamp.tv_sec + b.timestamp.tv_usec / 1e6;
					qn++; gap -= copies * DF; give = 1;
					pthread_cond_signal(&cv);
				} else { dropped += gap; gap = 0; }
			}
		} else gap = 0;
		pthread_mutex_unlock(&mu);
		if (!give) requeue(b.index);

		double tn = now();
		if (tn - trate >= 2) { printf("{\"event\":\"rate\",\"fps\":%.2f}\n", nrate / (tn - trate)); trate = tn; nrate = 0; }
		if (tn - tcheck >= 1) {
			tcheck = tn;
			if (query(&t2) || t2.bt.width != t.bt.width || t2.bt.height != t.bt.height ||
			    llabs((long long)t2.bt.pixelclock - (long long)t.bt.pixelclock) > 2000000) {
				if (++bad >= 3) die("signal changed");
			} else bad = 0;
		}
	}
}
