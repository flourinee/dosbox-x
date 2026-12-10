/* Play-only adaptation of md0-code/dosbox-x-mcp's frame-relative input timeline.
 * Upstream attribution and MIT notice: contrib/qa-mcp/UPSTREAM-LICENSE.txt.
 * Transport and rendered pixels come from this DOSBox-X checkout. */
#include "debug_qa.h"
#include "dosbox.h"
#if C_DEBUG
#include "bios_disk.h"
#include "debug_mcp.h"
#include "dos_inc.h"
#include "keyboard.h"
#include "mouse.h"
#include <algorithm>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <set>
#include <sstream>
#include <zlib.h>

bool QA_SaveSlot(unsigned slot, bool load);
bool IsDebuggerActive();
bool IsDebuggerRunwatch();
void QA_MouseMove(int x, int y, unsigned width, unsigned height, bool relative);

namespace
{
struct Frame {
    unsigned width = 0, height = 0, bpp = 0;
    bool double_width = false, double_height = false;
    std::vector<uint8_t> pixels, palette;
};
enum class Action { Key, Button, Move, Relative, Mark };
struct Event {
    unsigned at;
    Action action;
    int a;
    int b;
};

Frame picture;
uint64_t frame = 0, first_frame = 0, ticket = 0, actual_end = 0;
std::vector<Event> events;
std::vector<uint64_t> applied;
size_t next_event = 0;
unsigned timeline_width = 0, timeline_height = 0;
std::set<int> keys, buttons;
bool enabled = false;
std::string progress = "idle";
enum class StateJob { None, Save, Load };
StateJob state_job = StateJob::None;
unsigned state_slot = 0;

void release_input()
{
    for (int key : keys)
        KEYBOARD_AddKey(static_cast<KBD_KEYS>(key), false);
    for (int button : buttons)
        Mouse_ButtonReleased(static_cast<uint8_t>(button));
    keys.clear();
    buttons.clear();
}
void cancel()
{
    release_input();
    state_job = StateJob::None;
    events.clear();
    next_event = 0;
    if (progress == "pending")
        progress = "cancelled";
}
std::string hex(const uint8_t *s, size_t size)
{
    static const char digits[] = "0123456789abcdef";
    std::string result(size * 2, '0');
    for (size_t i = 0; i < size; ++i) {
        result[2 * i] = digits[s[i] >> 4];
        result[2 * i + 1] = digits[s[i] & 15];
    }
    return result;
}
bool fail(std::vector<std::string> &reply, const char *message)
{
    reply.emplace_back(message);
    return false;
}
bool at_end(std::istringstream &in)
{
    in >> std::ws;
    return in.eof();
}
bool read_event(std::istringstream &in, Event &e)
{
    std::string type;
    int offset;
    if (!(in >> offset >> type >> e.a >> e.b) || offset < 0 || offset > 36000)
        return false;
    e.at = static_cast<unsigned>(offset);
    if (type == "key") {
        e.action = Action::Key;
        return e.a > KBD_NONE && e.a < KBD_LAST && (e.b == 0 || e.b == 1);
    }
    if (type == "button") {
        e.action = Action::Button;
        return e.a >= 0 && e.a < 3 && (e.b == 0 || e.b == 1);
    }
    if (type == "move") {
        e.action = Action::Move;
        return e.a >= 0 && e.b >= 0 && unsigned(e.a) < picture.width &&
               unsigned(e.b) < picture.height;
    }
    if (type == "relative") {
        e.action = Action::Relative;
        return e.a >= -127 && e.a <= 127 && e.b >= -127 && e.b <= 127;
    }
    e.action = Action::Mark;
    return type == "mark" && e.a == 0 && e.b == 0;
}
void apply(const Event &event)
{
    switch (event.action) {
    case Action::Key:
        if (event.b ? keys.insert(event.a).second : keys.erase(event.a) != 0)
            KEYBOARD_AddKey(static_cast<KBD_KEYS>(event.a), event.b != 0);
        break;
    case Action::Button:
        if (event.b && buttons.insert(event.a).second)
            Mouse_ButtonPressed(static_cast<uint8_t>(event.a));
        if (!event.b && buttons.erase(event.a))
            Mouse_ButtonReleased(static_cast<uint8_t>(event.a));
        break;
    case Action::Move:
    case Action::Relative:
        QA_MouseMove(event.a, event.b, picture.width, picture.height,
                     event.action == Action::Relative);
        break;
    case Action::Mark:
        break;
    }
}
} // namespace

bool QA_Active() { return enabled && ControlServer_IsConnected(); }
void QA_InvalidateFrame() { picture = Frame{}; }
void QA_Reset()
{
    cancel();
    enabled = false;
    applied.clear();
    progress = "idle";
    QA_InvalidateFrame();
}

void QA_Frame(unsigned width, unsigned height, unsigned bpp, unsigned pitch, const uint8_t *pixels,
              const uint8_t *palette, bool dw, bool dh)
{
    if (!QA_Active())
        return;
    ++frame;
    const size_t stride = size_t(width) * ((bpp + 7) / 8);
    if (!pixels || !width || !height || stride > pitch || stride * height > 16 * 1024 * 1024 ||
        !(bpp == 8 || bpp == 15 || bpp == 16 || bpp == 32) || (bpp == 8 && !palette)) {
        QA_InvalidateFrame();
        if (!events.empty()) {
            cancel();
            progress = "unsupported_mode";
        }
        return;
    }
    const bool resize = width != timeline_width || height != timeline_height;
    picture.width = width;
    picture.height = height;
    picture.bpp = bpp;
    picture.double_width = dw && !dh;
    picture.double_height = dh && !dw;
    picture.pixels.resize(stride * height);
    for (unsigned y = 0; y < height; ++y)
        std::memcpy(picture.pixels.data() + y * stride, pixels + size_t(y) * pitch, stride);
    if (bpp == 8) {
        picture.palette.resize(768);
        for (unsigned i = 0; i < 256; ++i)
            std::memcpy(&picture.palette[i * 3], palette + i * 4, 3);
    } else
        picture.palette.clear();
    if (events.empty())
        return;
    if (resize && std::any_of(events.begin() + next_event, events.end(),
                              [](const Event &e) { return e.action == Action::Move; })) {
        cancel();
        progress = "video_mode_changed";
        return;
    }
    while (next_event < events.size() && frame - first_frame >= events[next_event].at) {
        apply(events[next_event++]);
        applied.push_back(frame);
    }
    if (next_event == events.size()) {
        release_input();
        events.clear();
        actual_end = frame;
        progress = "done";
    }
}

void QA_Idle()
{
    if (!QA_Active() || state_job == StateJob::None)
        return;
    const bool loading = state_job == StateJob::Load;
    state_job = StateJob::None;
    try {
        progress = QA_SaveSlot(state_slot, loading) ? "done" : "state_failed";
        if (!loading && progress == "done" && std::fflush(nullptr))
            progress = "flush_failed";
    } catch (...) {
        progress = "state_failed";
    }
    if (loading)
        QA_InvalidateFrame();
    actual_end = frame;
}

bool QA_Command(const std::string &payload, std::vector<std::string> &reply)
{
    std::istringstream in(payload);
    std::string op;
    in >> op;
    if (op == "IDENT" && at_end(in)) {
        const char *nonce = std::getenv("DOSBOX_X_QA_SESSION");
        reply.emplace_back(nonce ? nonce : "-");
        return true;
    }
    if (op == "STATUS" && at_end(in)) {
        enabled = true;
        std::ostringstream s;
        s << "QA1 " << (IS_PC98_ARCH ? "pc98" : "pc") << " " << frame << " " << picture.width << " "
          << picture.height << " "
          << (IsDebuggerActive() && !IsDebuggerRunwatch() ? "paused" : "running");
        reply.push_back(s.str());
        return true;
    }
    if (!enabled)
        return fail(reply, "negotiate QA STATUS first");
    if (op == "CONTEXT" && at_end(in)) {
        std::string drives, images;
        for (unsigned i = 0; i < DOS_DRIVES; ++i)
            drives += Drives[i] ? '1' : '0';
        for (unsigned i = 0; i < MAX_DISK_IMAGES; ++i)
            images += imageDiskList[i] ? '1' : '0';
        reply.push_back(
            std::string(dos_kernel_disabled ? "boot " : "dos ") + drives + " " + images + " " +
            hex(reinterpret_cast<const uint8_t *>(RunningProgram.data()), RunningProgram.size()));
        return true;
    }
    if (op == "FRAME" && at_end(in)) {
        if (picture.pixels.empty())
            return fail(reply, "no complete rendered frame available");
        uLongf count = compressBound(static_cast<uLong>(picture.pixels.size()));
        std::vector<uint8_t> packed(count);
        if (compress2(packed.data(), &count, picture.pixels.data(),
                      static_cast<uLong>(picture.pixels.size()), Z_BEST_SPEED) != Z_OK)
            return fail(reply, "frame compression failed");
        std::ostringstream s;
        s << frame << " " << picture.width << " " << picture.height << " " << picture.bpp << " "
          << picture.double_width << " " << picture.double_height;
        reply.push_back(s.str());
        reply.push_back(
            picture.palette.empty() ? "-" : hex(picture.palette.data(), picture.palette.size()));
        for (size_t i = 0; i < count; i += 4096)
            reply.push_back(hex(&packed[i], std::min<size_t>(4096, count - i)));
        return true;
    }
    if (op == "CANCEL" && at_end(in)) {
        cancel();
        reply.push_back(progress);
        return true;
    }
    if (op == "RESULT") {
        uint64_t id = 0;
        if (!(in >> id) || !at_end(in) || !id || id != ticket)
            return fail(reply, "unknown ticket");
        std::ostringstream s;
        s << progress << " " << first_frame << " " << actual_end;
        for (const auto stamp : applied)
            s << " " << stamp;
        reply.push_back(s.str());
        return true;
    }
    if (progress == "pending")
        return fail(reply, "another operation is pending");
    if (op == "TIMELINE") {
        std::vector<Event> pending;
        while (!at_end(in)) {
            Event e{};
            if (pending.size() >= 1024 || !read_event(in, e))
                return fail(reply, "invalid timeline event");
            pending.push_back(e);
        }
        if (pending.empty() || picture.pixels.empty())
            return fail(reply, "empty timeline or no complete frame");
        std::stable_sort(pending.begin(), pending.end(),
                         [](const Event &a, const Event &b) { return a.at < b.at; });
        events.swap(pending);
        timeline_width = picture.width;
        timeline_height = picture.height;
    } else if (op == "SAVE" || op == "LOAD") {
        int slot = 0;
        if (!(in >> slot) || !at_end(in) || slot < 1 || slot > 100)
            return fail(reply, "slot must be 1..100");
        state_slot = static_cast<unsigned>(slot) - 1;
        state_job = op == "LOAD" ? StateJob::Load : StateJob::Save;
    } else
        return fail(reply, "unknown QA operation");
    next_event = 0;
    applied.clear();
    actual_end = 0;
    first_frame = frame + 1;
    progress = "pending";
    reply.push_back(std::to_string(++ticket));
    return true;
}
#endif
