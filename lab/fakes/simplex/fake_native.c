/*
 * fake_native.c — scriptable stand-in for libsimplex (the C ABI boundary the
 * medre SimpleXChat worker actually talks to).
 *
 * Spawn-contract note (2026-12-19): the worker at adapter commit c4c78e0
 * does NOT spawn a CLI binary.  `SimplexChatSession` spawns the worker as
 * `python -m medre.adapters.simplexchat.worker` (session.py:63-77), and the
 * worker calls `ChatApi.init` from the pinned simplex_chat 7.1.3 SDK, which
 * dlopens `libsimplex.so` — resolved from `SIMPLEX_LIBS_DIR` (set by the
 * adapter's own `libs_dir` config field, session.py:67) — and exchanges
 * JSON strings over the eight chat_* C ABI functions (_native.py:53-78).
 * This file impersonates exactly that boundary: same symbols, same JSON
 * shapes, same malloc/free convention, no adapter code involved.
 *
 * Control surface (read once at chat_migrate_init):
 *   MEDRE_SIMPLEX_FAKE_SCRIPT  path to a line-based script:
 *     user <id>                     active user id (default 1)
 *     event <json>                  queue one inbound event, verbatim
 *     respond <prefix> :: <json>    canned chat_send_cmd result (incl.
 *                                   {"result": ...} wrapper); first match
 *                                   wins; the prefix carries spaces
 *     delay_event_ms <n>            sleep n ms before the next delivered event
 *   MEDRE_SIMPLEX_FAKE_LOG     path to append the recorded exchange (JSONL);
 *                              every command/response pair and every event
 *                              handed to the worker is recorded here — the
 *                              rig asserts behaviours from this log.
 *
 * Build: build.sh (gcc -shared -fPIC).  Results are malloc()d and freed by
 * the host via libc free() — the same allocator, per HandleCResult.
 */

#define _GNU_SOURCE
#include <pthread.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>
#include <fcntl.h>

#define MAX_EVENTS 32
#define MAX_RESPONDS 32
#define LINE_MAX 16384

static char *script_events[MAX_EVENTS];
static int   n_events = 0, next_event = 0;
static char *resp_prefix[MAX_RESPONDS];
static char *resp_value[MAX_RESPONDS];
static int   n_responds = 0;
static int   event_delay_ms = 0;
static long  user_id = 1;

static int   log_fd = -1;
static long  sent_items = 0;
static pthread_mutex_t lock = PTHREAD_MUTEX_INITIALIZER;

static char *xstrdup(const char *s) {
    size_t n = strlen(s) + 1;
    char *p = malloc(n);
    if (!p) abort();
    memcpy(p, s, n);
    return p;
}

static char *result(const char *fmt, ...) {
    char buf[LINE_MAX];
    va_list ap;
    va_start(ap, fmt);
    vsnprintf(buf, sizeof buf, fmt, ap);
    va_end(ap);
    return xstrdup(buf);
}

/* Append one JSONL record to the recorded-exchange log. */
static void logj(const char *dir, const char *fmt, ...) {
    if (log_fd < 0) return;
    char body[LINE_MAX], esc[LINE_MAX], line[2 * LINE_MAX + 64];
    va_list ap;
    va_start(ap, fmt);
    vsnprintf(body, sizeof body, fmt, ap);
    va_end(ap);
    /* json-escape body */
    size_t o = 0;
    for (const unsigned char *p = (const unsigned char *)body; *p && o + 7 < sizeof esc; p++) {
        unsigned char c = *p;
        if (c == '"' || c == '\\') esc[o++] = '\\';
        if (c == '\n') { esc[o++] = '\\'; c = 'n'; }
        else if (c == '\t') { esc[o++] = '\\'; c = 't'; }
        if (c < 0x20) o += (size_t)snprintf(esc + o, 8, "\\u%04x", c);
        else esc[o++] = (char)c;
    }
    esc[o] = 0;
    struct timespec ts;
    clock_gettime(CLOCK_REALTIME, &ts);
    int n = snprintf(line, sizeof line, "{\"fake\":\"libsimplex\",\"pid\":%d,\"t\":%lld,\"dir\":\"%s\",\"%s\":\"%s\"}\n",
                     (int)getpid(), (long long)ts.tv_sec * 1000000 + ts.tv_nsec / 1000, dir,
                     dir, esc);
    pthread_mutex_lock(&lock);
    if (write(log_fd, line, (size_t)n) < 0) { /* evidence stays best-effort */ }
    pthread_mutex_unlock(&lock);
}

/* One command/response pair as two independently escaped JSON strings:
 * cmd and res carry quotes of their own, so they must never be re-parsed
 * as nested JSON — the runner matches on the string fields. */
static void log_exchange(const char *cmd, const char *res) {
    if (log_fd < 0) return;
    char ecmd[LINE_MAX], eres[2 * LINE_MAX], line[3 * LINE_MAX + 96];
    struct timespec ts;
    clock_gettime(CLOCK_REALTIME, &ts);
    size_t o = 0;
    for (const unsigned char *p = (const unsigned char *)cmd; *p && o + 7 < sizeof ecmd; p++) {
        unsigned char c = *p;
        if (c == '"' || c == '\\') ecmd[o++] = '\\';
        if (c < 0x20) o += (size_t)snprintf(ecmd + o, 8, "\\u%04x", c);
        else ecmd[o++] = (char)c;
    }
    ecmd[o] = 0;
    o = 0;
    for (const unsigned char *p = (const unsigned char *)res; *p && o + 7 < sizeof eres; p++) {
        unsigned char c = *p;
        if (c == '"' || c == '\\') eres[o++] = '\\';
        if (c < 0x20) o += (size_t)snprintf(eres + o, 8, "\\u%04x", c);
        else eres[o++] = (char)c;
    }
    eres[o] = 0;
    int n = snprintf(line, sizeof line,
                     "{\"fake\":\"libsimplex\",\"pid\":%d,\"t\":%lld,"
                     "\"dir\":\"exchange\",\"cmd\":\"%s\",\"res\":\"%.22000s\"}\n",
                     (int)getpid(), (long long)ts.tv_sec * 1000000 + ts.tv_nsec / 1000,
                     ecmd, eres);
    pthread_mutex_lock(&lock);
    if (write(log_fd, line, (size_t)n) < 0) { /* evidence stays best-effort */ }
    pthread_mutex_unlock(&lock);
}

static void load_script(void) {
    const char *path = getenv("MEDRE_SIMPLEX_FAKE_SCRIPT");
    if (!path) return;
    FILE *f = fopen(path, "r");
    if (!f) return;
    char line[LINE_MAX];
    while (fgets(line, sizeof line, f)) {
        size_t n = strlen(line);
        while (n && (line[n - 1] == '\n' || line[n - 1] == '\r')) line[--n] = 0;
        char *s = line;
        while (*s == ' ' || *s == '\t') s++;
        if (!*s || *s == '#') continue;
        char *sp = strchr(s, ' ');
        if (sp) *sp++ = 0;
        if (!strcmp(s, "user")) {
            if (sp) user_id = strtol(sp, NULL, 10);
        } else if (!strcmp(s, "delay_event_ms")) {
            if (sp) event_delay_ms = atoi(sp);
        } else if (!strcmp(s, "event")) {
            if (sp && n_events < MAX_EVENTS) script_events[n_events++] = xstrdup(sp);
        } else if (!strcmp(s, "respond")) {
            /* `respond <prefix> :: <json>` — chat command prefixes contain
             * spaces (/_get item info #1 7), so the value is delimited. */
            if (!sp) continue;
            char *sp2 = strstr(sp, " :: ");
            if (sp2 && n_responds < MAX_RESPONDS) {
                *sp2 = 0;
                resp_prefix[n_responds] = xstrdup(sp);
                resp_value[n_responds] = xstrdup(sp2 + 4);
                n_responds++;
            }
        }
    }
    fclose(f);
    logj("script", "{\"user\":%ld,\"events\":%d,\"responds\":%d,\"delay_event_ms\":%d}",
         user_id, n_events, n_responds, event_delay_ms);
}

static char *active_user(void) {
    return result("{\"result\":{\"type\":\"activeUser\",\"user\":{\"userId\":%ld,"
                  "\"profile\":{\"displayName\":\"fake-owner\",\"fullName\":\"\",\"peerType\":\"bot\"},"
                  "\"activeOrder\":1,\"userChatRelay\":false}}}", user_id);
}

static const char *scripted_response(const char *cmd) {
    for (int i = 0; i < n_responds; i++)
        if (!strncmp(cmd, resp_prefix[i], strlen(resp_prefix[i])))
            return resp_value[i];
    return NULL;
}

/* ---- chat command dispatch ------------------------------------------- */

/* Copy the value of a JSON string key out of a command body.  The SDK
 * serializes with `': '` separators (json.dumps default), so any amount of
 * whitespace around the colon is allowed; a key-shaped match must be followed
 * by a colon so the `"type": "text"` value never matches the `"text"` key. */
static void extract_json_string(const char *cmd, const char *key, char *out, size_t cap) {
    out[0] = 0;
    const char *p = cmd;
    while ((p = strstr(p, key)) != NULL) {
        const char *q = p + strlen(key);
        while (*q == ' ' || *q == '\t') q++;
        if (*q != ':') { p += strlen(key); continue; }
        q++;
        while (*q == ' ' || *q == '\t') q++;
        if (*q != '"') return;
        q++;
        size_t o = 0;
        while (*q && o + 2 < cap) {
            if (*q == '\\' && q[1]) { out[o++] = '\\'; out[o++] = q[1]; q += 2; continue; }
            if (*q == '"') break;
            out[o++] = *q++;
        }
        out[o] = 0;
        return;
    }
}

static char *handle_cmd(const char *cmd) {
    const char *scripted = scripted_response(cmd);
    if (scripted) return xstrdup(scripted);
    char ref = 0;
    long chat_no = 0;
    if (sscanf(cmd, "/_send %c%ld", &ref, &chat_no) == 2 && (ref == '#' || ref == '@')) {
        long item = ++sent_items;
        const char *info = (ref == '#')
            ? "{\"type\":\"group\",\"groupInfo\":{\"groupId\":%ld}}"
            : "{\"type\":\"direct\",\"contact\":{\"contactId\":%ld}}";
        char text[4096];
        extract_json_string(cmd, "\"text\"", text, sizeof text);
        char info_j[256];
        snprintf(info_j, sizeof info_j, info, chat_no);
        return result("{\"result\":{\"type\":\"newChatItems\",\"user\":{\"userId\":%ld},"
                      "\"chatItems\":[{\"chatInfo\":%s,\"chatItem\":{\"itemId\":%ld,"
                      "\"meta\":{\"itemId\":%ld},\"content\":{\"type\":\"sndMsgContent\","
                      "\"msgContent\":{\"type\":\"text\",\"text\":\"%s\"}}}}]}}",
                      user_id, info_j, item, item, text);
    }
    if (!strncmp(cmd, "/_start", 7))
        return result("{\"result\":{\"type\":\"chatStarted\"}}");
    if (!strcmp(cmd, "/_stop"))
        return result("{\"result\":{\"type\":\"chatStopped\"}}");
    if (!strcmp(cmd, "/user") || !strncmp(cmd, "/_create user ", 14))
        return active_user();
    if (!strncmp(cmd, "/_get chat ", 11))
        return result("{\"result\":{\"type\":\"apiChat\",\"user\":{\"userId\":%ld},"
                      "\"chat\":{\"chatItems\":[]}}}", user_id);
    if (!strncmp(cmd, "/_get item info ", 16))
        /* Absence is the honest default: the edit/quote fallback paths are the
         * behaviours under test, and the script overrides for positive rows. */
        return result("{\"error\":{\"type\":\"error\",\"message\":\"fake: item not found\","
                      "\"errorType\":{\"type\":\"error\",\"message\":\"fake: item not found\"},"
                      "\"storeError\":{\"type\":\"chatItemNotFound\"}}}");
    if (!strncmp(cmd, "/_contacts ", 11))
        return result("{\"result\":{\"type\":\"contactsList\",\"user\":{\"userId\":%ld},\"contacts\":[]}}", user_id);
    if (!strncmp(cmd, "/_groups ", 9))
        return result("{\"result\":{\"type\":\"groupsList\",\"user\":{\"userId\":%ld},"
                      "\"groups\":[{\"type\":\"group\",\"groupInfo\":{\"groupId\":1}}]}}", user_id);
    if (!strncmp(cmd, "/_get link #", 12) || !strncmp(cmd, "/_create link #", 15))
        return result("{\"result\":{\"type\":\"%s\",\"user\":{\"userId\":%ld},\"groupLink\":"
                      "{\"acceptMemberRole\":\"member\",\"connLinkContact\":{\"connShortLink\":null,"
                      "\"connFullLink\":\"https://smp.simplex.im/fake-group-link\"}}}}",
                      !strncmp(cmd, "/_create link", 13) ? "groupLinkCreated" : "groupLink", user_id);
    if (!strncmp(cmd, "/connect", 8))
        return result("{\"result\":{\"type\":\"sentConfirmation\",\"user\":{\"userId\":%ld}}}", user_id);
    if (!strncmp(cmd, "/_address ", 10))
        return result("{\"result\":{\"type\":\"userContactLinkCreated\",\"user\":{\"userId\":%ld},"
                      "\"connLinkContact\":{\"connShortLink\":null,"
                      "\"connFullLink\":\"https://smp.simplex.im/fake-address\"}}}", user_id);
    if (!strncmp(cmd, "/_show_address ", 15))
        return result("{\"result\":{\"type\":\"userContactLink\",\"user\":{\"userId\":%ld},"
                      "\"contactLink\":{\"connLinkContact\":{\"connShortLink\":null,"
                      "\"connFullLink\":\"https://smp.simplex.im/fake-address\"},"
                      "\"addressSettings\":{\"businessAddress\":false,"
                      "\"autoAccept\":{\"acceptIncognito\":false}}}}}", user_id);
    if (!strncmp(cmd, "/_address_settings ", 19))
        return result("{\"result\":{\"type\":\"userContactLinkUpdated\",\"user\":{\"userId\":%ld}}}", user_id);
    return result("{\"error\":{\"type\":\"error\",\"message\":\"fake: unsupported command\","
                  "\"errorType\":{\"type\":\"commandError\",\"message\":\"fake: unsupported command\"}}}");
}

/* ---- the eight chat_* ABI functions ----------------------------------- */

void *chat_migrate_init(const char *path, const char *key, const char *confirm, void **out_ctrl) {
    const char *log_path = getenv("MEDRE_SIMPLEX_FAKE_LOG");
    if (log_path) log_fd = open(log_path, O_WRONLY | O_CREAT | O_APPEND, 0600);
    load_script();
    logj("init", "{\"db_prefix\":\"%.200s\",\"db_key_len\":%zu,\"confirm\":\"%.20s\",\"user\":%ld}",
         path ? path : "", key ? strlen(key) : (size_t)0, confirm ? confirm : "", user_id);
    if (out_ctrl) *out_ctrl = (void *)1; /* opaque controller token, never dereferenced */
    return result("{\"type\":\"ok\"}");
}

void *chat_close_store(void *ctrl) {
    (void)ctrl;
    logj("close", "{\"token\":%ld}", (long)(intptr_t)ctrl);
    /* The SDK's HandleCResult raises on a NULL result: an empty string is the
     * C-side "nothing to say", matching Mobile.hs `fromMaybe ""`. */
    return xstrdup("");
}

void *chat_send_cmd(void *ctrl, const char *cmd) {
    (void)ctrl;
    pthread_mutex_lock(&lock);
    char *res = handle_cmd(cmd ? cmd : "");
    pthread_mutex_unlock(&lock);
    log_exchange(cmd ? cmd : "", res);
    return res;
}

void *chat_recv_msg_wait(void *ctrl, int wait_us) {
    (void)ctrl;
    pthread_mutex_lock(&lock);
    if (next_event < n_events) {
        char *res = result("{\"result\":%s}", script_events[next_event++]);
        pthread_mutex_unlock(&lock);
        if (event_delay_ms > 0) usleep((useconds_t)event_delay_ms * 1000);
        logj("event", "%s", res);
        return res;
    }
    pthread_mutex_unlock(&lock);
    usleep((useconds_t)(wait_us > 0 ? wait_us : 1)); /* no events: block like the real core */
    return xstrdup(""); /* timeout marker: non-NULL empty string, never NULL */
}

void *chat_write_file(void *ctrl, const char *path, const char *data, int len) {
    (void)ctrl; (void)path; (void)data; (void)len;
    return result("{\"error\":{\"type\":\"error\",\"message\":\"fake: chat_write_file unsupported\"}}");
}

const unsigned char *chat_read_file(const char *path, const char *key, const char *nonce) {
    (void)path; (void)key; (void)nonce;
    return NULL;
}

void *chat_encrypt_file(void *ctrl, const char *src, const char *dst) {
    (void)ctrl; (void)src; (void)dst;
    return result("{\"error\":{\"type\":\"error\",\"message\":\"fake: chat_encrypt_file unsupported\"}}");
}

void *chat_decrypt_file(const char *src, const char *key, const char *nonce, const char *dst) {
    (void)src; (void)key; (void)nonce; (void)dst;
    return result("{\"error\":{\"type\":\"error\",\"message\":\"fake: chat_decrypt_file unsupported\"}}");
}

void hs_init_with_rtsopts(int *argc, char ***argv) {
    (void)argc; (void)argv; /* Haskell RTS bootstrap is a no-op in the stand-in */
}
