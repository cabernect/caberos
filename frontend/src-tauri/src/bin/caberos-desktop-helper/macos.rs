//! macOS desktop implementation — AXUIElement observation/action, CGEvent
//! input, CGWindowList capture, NSRunningApplication activation.
//!
//! Safety notes: all AppKit/CoreGraphics objects are used on the main
//! thread's runloop-free context — NSRunningApplication class methods are
//! callable without an NSApplication instance. CGEvent posts go to the
//! HID session tap. Protected surfaces are enforced here for EVERY input
//! path (element, coordinate, keyboard) — ambiguity fails closed.

use std::collections::HashMap;

use accessibility::ui_element::AXUIElement;
use accessibility::AXAttribute;
use accessibility::AXUIElementAttributes;
use accessibility_sys as axsys;
use core_foundation::base::{CFType, TCFType};
use core_foundation::dictionary::CFDictionary;
use core_foundation::number::CFNumber;
use core_foundation::string::CFString;
use core_graphics::access::ScreenCaptureAccess;
use core_graphics::display::CGDisplay;
use core_graphics::event::{CGEvent, CGEventFlags, CGEventTapLocation, CGEventType, CGKeyCode, CGMouseButton, KeyCode, ScrollEventUnit};
use core_graphics::event_source::{CGEventSource, CGEventSourceStateID};
use core_graphics::geometry::{CGPoint, CGRect, CGSize};
use core_graphics::image::CGImage;
use core_graphics::window::{
    kCGNullWindowID, kCGWindowImageBestResolution, kCGWindowImageBoundsIgnoreFraming,
    kCGWindowImageDefault, kCGWindowListOptionAll, kCGWindowListOptionIncludingWindow,
    kCGWindowListOptionOnScreenOnly, CGWindowListOption,
};
use foreign_types::ForeignType;
use objc2_app_kit::{NSApplicationActivationOptions, NSRunningApplication, NSWorkspace};
use serde_json::{json, Value};

use crate::{HelperError, Result};

const ERR_PERMISSION: &str = "permission_denied";
const ERR_PROTECTED: &str = "protected_target";
const ERR_STALE: &str = "stale_reference";
const ERR_INVALID: &str = "invalid_target";
const ERR_HELPER: &str = "helper_error";

fn err(code: &'static str, msg: impl Into<String>) -> HelperError {
    HelperError::new(code, msg)
}

// ---------------------------------------------------------------- state ----

fn protected_bundles() -> Vec<String> {
    let mut set = vec!["com.caberos.desktop".to_string()];
    if let Ok(extra) = std::env::var("CABEROS_PROTECTED_BUNDLE_IDS") {
        set.extend(extra.split(':').filter(|s| !s.is_empty()).map(String::from));
    }
    set
}

fn is_protected(bundle_id: &str) -> bool {
    protected_bundles().iter().any(|b| b == bundle_id)
}

// ------------------------------------------------------------ window info ---

#[derive(Clone, Debug)]
struct WinInfo {
    window_id: u32,
    owner_pid: i32,
    owner_name: String,
    name: String,
    layer: i32,
    x: f64,
    y: f64,
    w: f64,
    h: f64,
    on_screen: bool,
}

fn cf_to_string(v: &CFType) -> Option<String> {
    if v.instance_of::<CFString>() {
        let s = unsafe { CFString::wrap_under_get_rule(v.as_CFTypeRef() as _) };
        Some(s.to_string())
    } else if v.instance_of::<CFNumber>() {
        let n = unsafe { CFNumber::wrap_under_get_rule(v.as_CFTypeRef() as _) };
        n.to_i64()
            .map(|i| i.to_string())
            .or_else(|| n.to_f64().map(|f| f.to_string()))
    } else {
        None
    }
}

fn cf_to_f64(v: &CFType) -> Option<f64> {
    if v.instance_of::<CFNumber>() {
        let n = unsafe { CFNumber::wrap_under_get_rule(v.as_CFTypeRef() as _) };
        n.to_f64().or_else(|| n.to_i64().map(|i| i as f64))
    } else {
        None
    }
}

fn dict_get(dict: &CFDictionary<CFString, CFType>, key: &str) -> Option<CFType> {
    let k = CFString::new(key);
    dict.find(&k)
        .map(|item| unsafe { CFType::wrap_under_get_rule((*item).as_CFTypeRef()) })
}

fn window_list(option: CGWindowListOption) -> Vec<WinInfo> {
    let mut out = Vec::new();
    let Some(array) = CGDisplay::window_list_info(option, None) else {
        return out;
    };
    for item in array.iter() {
        let ct = unsafe { CFType::wrap_under_get_rule(*item as _) };
        if !ct.instance_of::<CFDictionary<CFString, CFType>>() {
            continue;
        }
        let dict = unsafe {
            CFDictionary::<CFString, CFType>::wrap_under_get_rule(ct.as_CFTypeRef() as _)
        };
        let get = |k: &str| dict_get(&dict, k);
        let num = |k: &str| get(k).and_then(|v| cf_to_f64(&v)).unwrap_or(0.0);
        let s = |k: &str| get(k).and_then(|v| cf_to_string(&v)).unwrap_or_default();
        let bounds = get("kCGWindowBounds").and_then(|b| {
            let bd = unsafe {
                CFDictionary::<CFString, CFType>::wrap_under_get_rule(b.as_CFTypeRef() as _)
            };
            Some((
                dict_get(&bd, "X").and_then(|v| cf_to_f64(&v)).unwrap_or(0.0),
                dict_get(&bd, "Y").and_then(|v| cf_to_f64(&v)).unwrap_or(0.0),
                dict_get(&bd, "Width").and_then(|v| cf_to_f64(&v)).unwrap_or(0.0),
                dict_get(&bd, "Height").and_then(|v| cf_to_f64(&v)).unwrap_or(0.0),
            ))
        });
        let Some((x, y, w, h)) = bounds else { continue };
        out.push(WinInfo {
            window_id: num("kCGWindowNumber") as u32,
            owner_pid: num("kCGWindowOwnerPID") as i32,
            owner_name: s("kCGWindowOwnerName"),
            name: s("kCGWindowName"),
            layer: num("kCGWindowLayer") as i32,
            x,
            y,
            w,
            h,
            on_screen: num("kCGWindowIsOnscreen") > 0.5,
        });
    }
    out
}

fn bundle_id_for_pid(pid: i32) -> Option<String> {
    let app = NSRunningApplication::runningApplicationWithProcessIdentifier(pid)?;
    app.bundleIdentifier().map(|s| s.to_string())
}

fn app_name_for_pid(pid: i32) -> Option<String> {
    let app = NSRunningApplication::runningApplicationWithProcessIdentifier(pid)?;
    app.localizedName().map(|s| s.to_string())
}

fn is_app_active(pid: i32) -> bool {
    NSRunningApplication::runningApplicationWithProcessIdentifier(pid)
        .map(|a| a.isActive())
        .unwrap_or(false)
}

fn frontmost_pid() -> Option<i32> {
    let ws = NSWorkspace::sharedWorkspace();
    let app = ws.frontmostApplication()?;
    Some(app.processIdentifier())
}

fn find_window(window_id: u32) -> Option<WinInfo> {
    window_list(kCGWindowListOptionAll)
        .into_iter()
        .find(|w| w.window_id == window_id)
}

fn windows_for_pid(pid: i32) -> Vec<WinInfo> {
    window_list(kCGWindowListOptionAll)
        .into_iter()
        .filter(|w| w.owner_pid == pid && w.layer == 0)
        .collect()
}

fn resolve_app(spec: &str) -> Result<(i32, String)> {
    let needle = spec.trim().to_lowercase();
    if let Ok(pid) = needle.parse::<i32>() {
        if pid > 0 {
            return Ok((pid, app_name_for_pid(pid).unwrap_or_else(|| format!("pid {pid}"))));
        }
    }
    // Search on-screen windows' owners first, then all windows.
    let mut candidates: Vec<(i32, String)> = Vec::new();
    for w in window_list(kCGWindowListOptionAll) {
        if w.layer == 0 && !candidates.iter().any(|(p, _)| *p == w.owner_pid) {
            candidates.push((w.owner_pid, w.owner_name.clone()));
        }
    }
    let mut best: Option<(i32, String)> = None;
    for (pid, name) in candidates {
        let bundle = bundle_id_for_pid(pid).unwrap_or_default().to_lowercase();
        let lname = name.to_lowercase();
        if bundle == needle || lname == needle || lname.contains(&needle) || bundle.contains(&needle) {
            best = Some((pid, name));
            break;
        }
    }
    if let Some((pid, name)) = best {
        return Ok((pid, name));
    }
    // Exact-name fallback via NSRunningApplication list is skipped — window
    // owners cover every GUI app that can be observed anyway.
    Err(err(ERR_INVALID, format!("no running app matching {spec:?}")))
}

// ------------------------------------------------------------- AX helpers ---

fn ax_attr_string(el: &AXUIElement, name: &str) -> Option<String> {
    let attr = AXAttribute::<CFType>::new(&CFString::new(name));
    let v = el.attribute(&attr).ok()?;
    cf_to_string(&v)
}

fn ax_point(el: &AXUIElement, name: &str) -> Option<(f64, f64)> {
    let attr = AXAttribute::<CFType>::new(&CFString::new(name));
    let v = el.attribute(&attr).ok()?;
    let value_ref = v.as_CFTypeRef() as axsys::AXValueRef;
    unsafe {
        let mut p = CGPoint::new(0.0, 0.0);
        if axsys::AXValueGetValue(
            value_ref,
            axsys::kAXValueTypeCGPoint,
            &mut p as *mut _ as *mut std::ffi::c_void,
        ) {
            Some((p.x, p.y))
        } else {
            None
        }
    }
}

fn ax_size(el: &AXUIElement) -> Option<(f64, f64)> {
    let attr = AXAttribute::<CFType>::new(&CFString::new("AXSize"));
    let v = el.attribute(&attr).ok()?;
    let value_ref = v.as_CFTypeRef() as axsys::AXValueRef;
    unsafe {
        let mut s = CGSize::new(0.0, 0.0);
        if axsys::AXValueGetValue(
            value_ref,
            axsys::kAXValueTypeCGSize,
            &mut s as *mut _ as *mut std::ffi::c_void,
        ) {
            Some((s.width, s.height))
        } else {
            None
        }
    }
}

fn ax_children(el: &AXUIElement) -> Vec<AXUIElement> {
    el.children()
        .map(|arr| arr.iter().map(|i| (*i).clone()).collect())
        .unwrap_or_default()
}

fn ax_windows(app: &AXUIElement) -> Vec<AXUIElement> {
    app.windows()
        .map(|arr| arr.iter().map(|i| (*i).clone()).collect())
        .unwrap_or_default()
}

fn ax_title(el: &AXUIElement) -> String {
    el.title()
        .ok()
        .map(|s| s.to_string())
        .filter(|s| !s.is_empty())
        .or_else(|| ax_attr_string(el, "AXDescription"))
        .or_else(|| ax_attr_string(el, "AXTitle"))
        .unwrap_or_default()
}

fn ax_value_string(el: &AXUIElement) -> String {
    let Ok(v) = el.value() else { return String::new() };
    cf_to_string(&v).unwrap_or_default()
}

fn ax_actions(el: &AXUIElement) -> Vec<String> {
    el.action_names()
        .map(|arr| arr.iter().map(|s| s.to_string()).collect())
        .unwrap_or_default()
}

struct AxNode {
    element: AXUIElement,
    path: Vec<u32>,
}

/// Depth-first walk collecting nodes that carry any usable label or action.
fn walk_ax(
    root: &AXUIElement,
    max_depth: u32,
    max_elements: usize,
) -> (Vec<AxNode>, bool) {
    let mut nodes = Vec::new();
    let mut truncated = false;
    fn visit(
        el: &AXUIElement,
        path: Vec<u32>,
        depth: u32,
        max_depth: u32,
        nodes: &mut Vec<AxNode>,
        truncated: &mut bool,
        max_elements: usize,
    ) {
        if nodes.len() >= max_elements {
            *truncated = true;
            return;
        }
        let role = ax_attr_string(el, "AXRole").unwrap_or_default();
        let title = ax_title(el);
        let value = ax_value_string(el);
        let has_signal = !title.is_empty()
            || !value.is_empty()
            || ax_attr_string(el, "AXDescription").is_some()
            || !ax_actions(el).is_empty();
        let keep = !role.is_empty() && has_signal;
        let children = if depth < max_depth {
            ax_children(el)
        } else {
            Vec::new()
        };
        if keep {
            nodes.push(AxNode {
                element: el.clone(),
                path: path.clone(),
            });
        }
        for (i, child) in children.iter().enumerate() {
            if nodes.len() >= max_elements {
                *truncated = true;
                break;
            }
            let mut p = path.clone();
            p.push(i as u32);
            visit(child, p, depth + 1, max_depth, nodes, truncated, max_elements);
        }
    }
    visit(
        root,
        Vec::new(),
        0,
        max_depth,
        &mut nodes,
        &mut truncated,
        max_elements,
    );
    (nodes, truncated)
}

fn resolve_ax_window(window_id: u32) -> Result<(i32, String, AXUIElement, AXUIElement, WinInfo)> {
    let winfo = find_window(window_id).ok_or_else(|| {
        err(ERR_INVALID, format!("window {window_id} not found — re-observe"))
    })?;
    let app_ax = AXUIElement::application(winfo.owner_pid);
    let wins = ax_windows(&app_ax);
    let mut best: Option<(AXUIElement, f64)> = None;
    for w in &wins {
        let pos = ax_point(w, "AXPosition").unwrap_or((f64::MAX, f64::MAX));
        let size = ax_size(w).unwrap_or((0.0, 0.0));
        let title = ax_title(w);
        let score = (pos.0 - winfo.x).abs()
            + (pos.1 - winfo.y).abs()
            + (size.0 - winfo.w).abs()
            + (size.1 - winfo.h).abs()
            + if title == winfo.name || winfo.name.is_empty() { 0.0 } else { 50.0 };
        if best.as_ref().map(|(_, s)| score < *s).unwrap_or(true) {
            best = Some((w.clone(), score));
        }
    }
    let (window_ax, score) = best.ok_or_else(|| {
        err(ERR_STALE, "window is no longer exposed to accessibility — re-observe")
    })?;
    if score > 200.0 {
        return Err(err(
            ERR_STALE,
            "window changed since observation — re-observe",
        ));
    }
    Ok((winfo.owner_pid, winfo.owner_name.clone(), app_ax, window_ax, winfo))
}

fn resolve_ax_element(
    window_ax: &AXUIElement,
    path: &[u32],
) -> Result<AXUIElement> {
    let mut cur = window_ax.clone();
    for &idx in path {
        let children = ax_children(&cur);
        let i = idx as usize;
        if i >= children.len() {
            return Err(err(
                ERR_STALE,
                "element path no longer resolves — the UI changed; re-observe",
            ));
        }
        cur = children[i].clone();
    }
    Ok(cur)
}

fn element_frame(el: &AXUIElement) -> (f64, f64, f64, f64) {
    let pos = ax_point(el, "AXPosition").unwrap_or((0.0, 0.0));
    let size = ax_size(el).unwrap_or((0.0, 0.0));
    (pos.0, pos.1, size.0, size.1)
}

// ------------------------------------------------------------- protected ---

/// Resolve the bundle id that owns a window — fail-closed helper for every
/// input path. Returns Err when ownership cannot be proven.
fn window_owner_bundle(window_id: u32) -> Result<Option<String>> {
    let winfo = find_window(window_id)
        .ok_or_else(|| err(ERR_STALE, format!("window {window_id} no longer exists")))?;
    bundle_id_for_pid(winfo.owner_pid)
        .map(Some)
        .ok_or_else(|| err(ERR_PROTECTED, "cannot prove window owner — refusing action"))
}

fn frontmost_bundle() -> Result<Option<String>> {
    let pid = frontmost_pid().ok_or_else(|| {
        err(ERR_PROTECTED, "cannot determine frontmost app — refusing keyboard input")
    })?;
    bundle_id_for_pid(pid)
        .map(Some)
        .ok_or_else(|| err(ERR_PROTECTED, "cannot prove frontmost app — refusing keyboard input"))
}

fn bundle_at_point(x: f64, y: f64) -> Result<Option<String>> {
    // window_list is front-to-back; first layer-0 window containing the
    // point is the click target.
    for w in window_list(kCGWindowListOptionOnScreenOnly) {
        if w.layer != 0 {
            continue;
        }
        if x >= w.x && x <= w.x + w.w && y >= w.y && y <= w.y + w.h {
            return bundle_id_for_pid(w.owner_pid)
                .map(Some)
                .ok_or_else(|| {
                    err(ERR_PROTECTED, "cannot prove click target owner — refusing")
                });
        }
    }
    Ok(None) // desktop background / wallpaper — not an app window
}

fn check_protected_window(window_id: u32) -> Result<()> {
    if let Some(bundle) = window_owner_bundle(window_id)? {
        if is_protected(&bundle) {
            return Err(err(
                ERR_PROTECTED,
                "refusing to act on CaberOS's own windows — consent, grant \
                 and approval controls are operator-only",
            ));
        }
    }
    Ok(())
}

fn check_protected_point(x: f64, y: f64) -> Result<()> {
    if let Some(bundle) = bundle_at_point(x, y)? {
        if is_protected(&bundle) {
            return Err(err(
                ERR_PROTECTED,
                "refusing to act on CaberOS's own windows — consent, grant \
                 and approval controls are operator-only",
            ));
        }
    }
    Ok(())
}

fn check_protected_keyboard() -> Result<()> {
    if let Some(bundle) = frontmost_bundle()? {
        if is_protected(&bundle) {
            return Err(err(
                ERR_PROTECTED,
                "refusing keyboard input while a CaberOS window is focused — \
                 consent, grant and approval controls are operator-only",
            ));
        }
    }
    Ok(())
}

// --------------------------------------------------------------- actions ----

fn keycode_for(name: &str) -> Option<(CGKeyCode, Option<CGEventFlags>)> {
    let k = name.trim().to_lowercase();
    let (code, flag) = match k.as_str() {
        "cmd" | "command" => (KeyCode::COMMAND, Some(CGEventFlags::CGEventFlagCommand)),
        "ctrl" | "control" => (KeyCode::CONTROL, Some(CGEventFlags::CGEventFlagControl)),
        "opt" | "option" | "alt" => (KeyCode::OPTION, Some(CGEventFlags::CGEventFlagAlternate)),
        "shift" => (KeyCode::SHIFT, Some(CGEventFlags::CGEventFlagShift)),
        "fn" | "function" => (KeyCode::FUNCTION, Some(CGEventFlags::CGEventFlagSecondaryFn)),
        "return" | "enter" => (KeyCode::RETURN, None),
        "tab" => (KeyCode::TAB, None),
        "space" => (KeyCode::SPACE, None),
        "delete" | "backspace" => (KeyCode::DELETE, None),
        "esc" | "escape" => (KeyCode::ESCAPE, None),
        "capslock" => (KeyCode::CAPS_LOCK, None),
        "home" => (KeyCode::HOME, None),
        "end" => (KeyCode::END, None),
        "pageup" | "pgup" => (KeyCode::PAGE_UP, None),
        "pagedown" | "pgdn" => (KeyCode::PAGE_DOWN, None),
        "fwddelete" | "forwarddelete" => (KeyCode::FORWARD_DELETE, None),
        "help" => (KeyCode::HELP, None),
        "left" => (KeyCode::LEFT_ARROW, None),
        "right" => (KeyCode::RIGHT_ARROW, None),
        "down" => (KeyCode::DOWN_ARROW, None),
        "up" => (KeyCode::UP_ARROW, None),
        "f1" => (KeyCode::F1, None),
        "f2" => (KeyCode::F2, None),
        "f3" => (KeyCode::F3, None),
        "f4" => (KeyCode::F4, None),
        "f5" => (KeyCode::F5, None),
        "f6" => (KeyCode::F6, None),
        "f7" => (KeyCode::F7, None),
        "f8" => (KeyCode::F8, None),
        "f9" => (KeyCode::F9, None),
        "f10" => (KeyCode::F10, None),
        "f11" => (KeyCode::F11, None),
        "f12" => (KeyCode::F12, None),
        "volup" | "volumeup" => (KeyCode::VOLUME_UP, None),
        "voldown" | "volumedown" => (KeyCode::VOLUME_DOWN, None),
        "mute" => (KeyCode::MUTE, None),
        _ => {
            // Single printable ASCII char → ANSI keycode.
            if k.len() == 1 {
                let c = k.as_bytes()[0];
                let code: CGKeyCode = match c {
                    b'a' => 0x00, b's' => 0x01, b'd' => 0x02, b'f' => 0x03,
                    b'h' => 0x04, b'g' => 0x05, b'z' => 0x06, b'x' => 0x07,
                    b'c' => 0x08, b'v' => 0x09, b'b' => 0x0B, b'q' => 0x0C,
                    b'w' => 0x0D, b'e' => 0x0E, b'r' => 0x0F, b'y' => 0x10,
                    b't' => 0x11, b'1' => 0x12, b'2' => 0x13, b'3' => 0x14,
                    b'4' => 0x15, b'6' => 0x16, b'5' => 0x17, b'=' => 0x18,
                    b'9' => 0x19, b'7' => 0x1A, b'-' => 0x1B, b'8' => 0x1C,
                    b'0' => 0x1D, b']' => 0x1E, b'o' => 0x1F, b'u' => 0x20,
                    b'[' => 0x21, b'i' => 0x22, b'p' => 0x23, b'l' => 0x25,
                    b'j' => 0x26, b'\'' => 0x27, b'k' => 0x28, b';' => 0x29,
                    b'\\' => 0x2A, b',' => 0x2B, b'/' => 0x2C, b'n' => 0x2D,
                    b'm' => 0x2E, b'.' => 0x2F, b'`' => 0x32,
                    _ => return None,
                };
                (code, None)
            } else {
                return None;
            }
        }
    };
    Some((code, flag))
}

fn post_key(keycode: CGKeyCode, flags: CGEventFlags, down: bool) {
    let Ok(source) = CGEventSource::new(CGEventSourceStateID::HIDSystemState) else {
        return;
    };
    if let Ok(ev) = CGEvent::new_keyboard_event(source, keycode, down) {
        ev.set_flags(flags);
        ev.post(CGEventTapLocation::HID);
    }
}

fn perform_key_chord(keys: &[String]) -> Result<()> {
    let mut flags = CGEventFlags::empty();
    let mut presses: Vec<(CGKeyCode, Option<CGEventFlags>)> = Vec::new();
    for name in keys {
        let Some((code, flag)) = keycode_for(name) else {
            return Err(err(ERR_INVALID, format!("unknown key {name:?}")));
        };
        if let Some(f) = flag {
            flags |= f;
        } else {
            presses.push((code, None));
        }
    }
    if presses.is_empty() {
        return Err(err(ERR_INVALID, "key chord needs a non-modifier key"));
    }
    if presses.len() > 1 {
        return Err(err(ERR_INVALID, "at most one non-modifier key per chord"));
    }
    let (code, _) = presses[0];
    check_protected_keyboard()?;
    post_key(code, flags, true);
    post_key(code, flags, false);
    Ok(())
}

fn mouse_move_and_click(x: f64, y: f64) {
    let Ok(source) = CGEventSource::new(CGEventSourceStateID::HIDSystemState) else {
        return;
    };
    let point = CGPoint::new(x, y);
    if let Ok(mv) = CGEvent::new_mouse_event(source.clone(), CGEventType::MouseMoved, point, CGMouseButton::Left) {
        mv.post(CGEventTapLocation::HID);
    }
    if let Ok(down) = CGEvent::new_mouse_event(source.clone(), CGEventType::LeftMouseDown, point, CGMouseButton::Left) {
        down.post(CGEventTapLocation::HID);
    }
    if let Ok(up) = CGEvent::new_mouse_event(source, CGEventType::LeftMouseUp, point, CGMouseButton::Left) {
        up.post(CGEventTapLocation::HID);
    }
}

fn scroll_at(x: f64, y: f64, direction: &str, amount: i32) {
    let Ok(source) = CGEventSource::new(CGEventSourceStateID::HIDSystemState) else {
        return;
    };
    // Move the pointer first — scroll wheel events go to the hover target.
    let point = CGPoint::new(x, y);
    if let Ok(mv) = CGEvent::new_mouse_event(source.clone(), CGEventType::MouseMoved, point, CGMouseButton::Left) {
        mv.post(CGEventTapLocation::HID);
    }
    let amt = amount.max(1).min(50);
    let (w1, w2) = match direction {
        "up" => (amt, 0),
        "down" => (-amt, 0),
        "left" => (0, -amt),
        "right" => (0, amt),
        _ => (amt, 0),
    };
    if let Ok(ev) = CGEvent::new_scroll_event(
        source,
        ScrollEventUnit::LINE,
        1,
        w1,
        w2,
        0,
    ) {
        ev.post(CGEventTapLocation::HID);
    }
}

fn ax_press_or_click(el: &AXUIElement) -> Result<()> {
    let actions = ax_actions(el);
    if actions.iter().any(|a| a == "AXPress") {
        el.perform_action(&CFString::new("AXPress"))
            .map_err(|e| err(ERR_HELPER, format!("AXPress failed: {e}")))?;
        return Ok(());
    }
    // No press action — click the element's center via CGEvent.
    let (x, y, w, h) = element_frame(el);
    if w <= 0.0 || h <= 0.0 {
        return Err(err(ERR_INVALID, "element has no actionable frame"));
    }
    mouse_move_and_click(x + w / 2.0, y + h / 2.0);
    Ok(())
}

fn set_ax_text(el: &AXUIElement, text: &str) -> Result<()> {
    let subrole = ax_attr_string(el, "AXSubrole").unwrap_or_default();
    let role = ax_attr_string(el, "AXRole").unwrap_or_default();
    if subrole == "AXSecureTextField" || role == "AXSecureTextField" {
        return Err(err(ERR_INVALID, "refusing to type into a secure text field"));
    }
    let cf = CFString::new(text);
    let attr_name = CFString::new("AXValue");
    let mut settable: u8 = 0;
    let check = unsafe {
        axsys::AXUIElementIsAttributeSettable(
            el.as_concrete_TypeRef(),
            attr_name.as_concrete_TypeRef(),
            &mut settable,
        )
    };
    if check != axsys::kAXErrorSuccess || settable == 0 {
        return Err(err(ERR_INVALID, "element does not accept text input"));
    }
    let set = unsafe {
        axsys::AXUIElementSetAttributeValue(
            el.as_concrete_TypeRef(),
            attr_name.as_concrete_TypeRef(),
            cf.as_concrete_TypeRef() as _,
        )
    };
    if set != axsys::kAXErrorSuccess {
        return Err(err(ERR_HELPER, format!("set AXValue failed (AXError {set})")));
    }
    Ok(())
}

fn fingerprint_matches(el: &AXUIElement, fp: &Value) -> Result<()> {
    let role = ax_attr_string(el, "AXRole").unwrap_or_default();
    let title = ax_title(el);
    let (x, y, w, h) = element_frame(el);
    let fp_role = fp.get("role").and_then(Value::as_str).unwrap_or("");
    let fp_title = fp.get("title").and_then(Value::as_str).unwrap_or("");
    let close = |a: f64, b: f64| (a - b).abs() <= 2.0;
    let fp_num = |k: &str| fp.get(k).and_then(Value::as_f64).unwrap_or(0.0);
    let title_ok = fp_title.is_empty()
        || title == fp_title
        || title.starts_with(&fp_title[..fp_title.len().min(120)]);
    if role != fp_role || !title_ok {
        return Err(err(ERR_STALE, "target changed since observation — re-observe"));
    }
    if !(close(x, fp_num("x"))
        && close(y, fp_num("y"))
        && close(w, fp_num("w"))
        && close(h, fp_num("h")))
    {
        return Err(err(ERR_STALE, "target moved since observation — re-observe"));
    }
    Ok(())
}

// -------------------------------------------------------------- screenshot ---

#[link(name = "ImageIO", kind = "framework")]
extern "C" {
    fn CGImageDestinationCreateWithData(
        data: *mut std::ffi::c_void,
        uti: core_foundation::string::CFStringRef,
        count: usize,
        options: *const std::ffi::c_void,
    ) -> *mut std::ffi::c_void;
    fn CGImageDestinationAddImage(
        dest: *mut std::ffi::c_void,
        image: *const std::ffi::c_void,
        properties: *const std::ffi::c_void,
    );
    fn CGImageDestinationFinalize(dest: *mut std::ffi::c_void) -> bool;
}

#[link(name = "CoreFoundation", kind = "framework")]
extern "C" {
    fn CFDataCreateMutable(
        allocator: *const std::ffi::c_void,
        capacity: isize,
    ) -> *mut std::ffi::c_void;
    fn CFDataGetLength(data: *const std::ffi::c_void) -> isize;
    fn CFDataGetBytePtr(data: *const std::ffi::c_void) -> *const u8;
}

fn cgimage_to_png(image: &CGImage) -> Result<Vec<u8>> {
    unsafe {
        let data = CFDataCreateMutable(std::ptr::null(), 0);
        if data.is_null() {
            return Err(err(ERR_HELPER, "mutable data allocation failed"));
        }
        let uti = CFString::new("public.png");
        let dest = CGImageDestinationCreateWithData(
            data,
            uti.as_concrete_TypeRef(),
            1,
            std::ptr::null(),
        );
        if dest.is_null() {
            core_foundation::base::CFRelease(data as _);
            return Err(err(ERR_HELPER, "ImageIO destination creation failed"));
        }
        CGImageDestinationAddImage(dest, image.as_ptr() as *const _, std::ptr::null());
        let ok = CGImageDestinationFinalize(dest);
        core_foundation::base::CFRelease(dest as _);
        let len = CFDataGetLength(data) as usize;
        let ptr = CFDataGetBytePtr(data);
        let bytes = if ok && !ptr.is_null() {
            std::slice::from_raw_parts(ptr, len).to_vec()
        } else {
            Vec::new()
        };
        core_foundation::base::CFRelease(data as _);
        if !ok {
            return Err(err(ERR_HELPER, "PNG encode failed"));
        }
        Ok(bytes)
    }
}

fn capture_png(window_id: Option<u32>) -> Result<(Vec<u8>, u32, u32)> {
    let (bounds, list_opt, wid, img_opt) = if let Some(id) = window_id {
        let w = find_window(id).ok_or_else(|| {
            err(ERR_STALE, format!("window {id} no longer exists"))
        })?;
        (
            CGRect::new(&CGPoint::new(w.x, w.y), &core_graphics::geometry::CGSize::new(w.w, w.h)),
            kCGWindowListOptionIncludingWindow,
            id,
            kCGWindowImageBoundsIgnoreFraming
                | kCGWindowImageBestResolution,
        )
    } else {
        (
            CGDisplay::main().bounds(),
            kCGWindowListOptionAll,
            kCGNullWindowID,
            kCGWindowImageDefault,
        )
    };
    let image = CGDisplay::screenshot(bounds, list_opt, wid, img_opt).ok_or_else(|| {
        err(
            ERR_PERMISSION,
            "screen capture failed — grant Screen Recording permission to CaberOS \
             in System Settings → Privacy & Security → Screen Recording",
        )
    })?;
    let png = cgimage_to_png(&image)?;
    Ok((png, image.width() as u32, image.height() as u32))
}

// --------------------------------------------------------------- dispatch ---

pub fn dispatch(method: &str, params: &Value) -> Result<Value> {
    match method {
        "initialize" => Ok(json!({"protocol": 1, "platform": "macos"})),
        "permissions" => permissions(),
        "list_apps" => list_apps(),
        "activate" => activate(params),
        "observe" => observe(params),
        "screenshot" => screenshot(params),
        "act" => act(params),
        "release_input" => {
            release_held();
            Ok(json!({"ok": true}))
        }
        "shutdown" => {
            release_held();
            Ok(json!({"ok": true}))
        }
        other => Err(err(ERR_INVALID, format!("unknown method {other:?}"))),
    }
}

fn permissions() -> Result<Value> {
    let accessibility = unsafe { axsys::AXIsProcessTrusted() };
    let screen = ScreenCaptureAccess::default().preflight();
    Ok(json!({
        "accessibility": if accessibility { "granted" } else { "denied" },
        "screen_recording": if screen { "granted" } else { "denied" },
    }))
}

fn require_accessibility() -> Result<()> {
    if unsafe { axsys::AXIsProcessTrusted() } {
        Ok(())
    } else {
        Err(err(
            ERR_PERMISSION,
            "Accessibility permission not granted — enable CaberOS in \
             System Settings → Privacy & Security → Accessibility",
        ))
    }
}

fn list_apps() -> Result<Value> {
    let mut by_pid: HashMap<i32, Vec<WinInfo>> = HashMap::new();
    for w in window_list(kCGWindowListOptionAll) {
        if w.layer == 0 {
            by_pid.entry(w.owner_pid).or_default().push(w);
        }
    }
    let front = frontmost_pid();
    let mut apps = Vec::new();
    for (pid, wins) in by_pid {
        let name = app_name_for_pid(pid)
            .or_else(|| wins.first().map(|w| w.owner_name.clone()))
            .unwrap_or_else(|| format!("pid {pid}"));
        let bundle = bundle_id_for_pid(pid);
        apps.push(json!({
            "pid": pid,
            "name": name,
            "bundle_id": bundle,
            "active": Some(pid) == front || is_app_active(pid),
            "windows": wins.iter().map(|w| json!({
                "window_id": w.window_id,
                "title": w.name,
                "x": w.x, "y": w.y, "width": w.w, "height": w.h,
                "on_screen": w.on_screen,
            })).collect::<Vec<_>>(),
        }));
    }
    apps.sort_by(|a, b| a["name"].as_str().cmp(&b["name"].as_str()));
    Ok(json!({"apps": apps}))
}

fn activate(params: &Value) -> Result<Value> {
    let spec = params
        .get("app")
        .and_then(Value::as_str)
        .ok_or_else(|| err(ERR_INVALID, "activate requires 'app'"))?;
    let (pid, name) = resolve_app(spec)?;
    let app = NSRunningApplication::runningApplicationWithProcessIdentifier(pid)
        .ok_or_else(|| err(ERR_INVALID, format!("app {name} is not running")))?;
    let ok = app.activateWithOptions(NSApplicationActivationOptions::empty());
    if !ok {
        return Err(err(ERR_HELPER, format!("could not activate {name}")));
    }
    Ok(json!({"ok": true, "activated": name, "pid": pid}))
}

fn winfo_score(wi: &WinInfo, x: f64, y: f64, w: f64, h: f64, title: &str) -> f64 {
    (wi.x - x).abs()
        + (wi.y - y).abs()
        + (wi.w - w).abs()
        + (wi.h - h).abs()
        + if wi.name.is_empty() || title.is_empty() || wi.name == title {
            0.0
        } else {
            40.0
        }
}

/// Match an AX window back to its CGWindowList entry so observations carry
/// a real window_id that `act` can resolve later.
fn match_winfo_for_ax(pid: i32, window_ax: &AXUIElement) -> Option<WinInfo> {
    let (x, y) = ax_point(window_ax, "AXPosition").unwrap_or((f64::MAX, f64::MAX));
    let (w, h) = ax_size(window_ax).unwrap_or((0.0, 0.0));
    let title = ax_title(window_ax);
    windows_for_pid(pid).into_iter().min_by(|a, b| {
        winfo_score(a, x, y, w, h, &title)
            .partial_cmp(&winfo_score(b, x, y, w, h, &title))
            .unwrap_or(std::cmp::Ordering::Equal)
    })
}

fn fallback_winfo(pid: i32, name: &str) -> WinInfo {
    WinInfo {
        window_id: 0,
        owner_pid: pid,
        owner_name: name.to_string(),
        name: String::new(),
        layer: 0,
        x: 0.0,
        y: 0.0,
        w: 0.0,
        h: 0.0,
        on_screen: true,
    }
}

fn observe(params: &Value) -> Result<Value> {
    require_accessibility()?;
    let max_depth = params
        .get("max_depth")
        .and_then(Value::as_u64)
        .unwrap_or(8)
        .clamp(1, 12) as u32;
    let max_elements = params
        .get("max_elements")
        .and_then(Value::as_u64)
        .unwrap_or(500)
        .clamp(1, 500) as usize;

    let (pid, app_name, window_ax, winfo) = if let Some(wid) =
        params.get("window_id").and_then(Value::as_u64)
    {
        let (p, n, _app, wax, wi) = resolve_ax_window(wid as u32)?;
        (p, n, wax, wi)
    } else if let Some(spec) = params.get("app").and_then(Value::as_str) {
        let (p, n) = resolve_app(spec)?;
        let app_ax = AXUIElement::application(p);
        let wins = ax_windows(&app_ax);
        if wins.is_empty() {
            return Err(err(ERR_INVALID, format!("{n} has no observable windows")));
        }
        // Prefer main → focused → first.
        let pick = app_ax
            .main_window()
            .ok()
            .or_else(|| app_ax.focused_window().ok())
            .unwrap_or_else(|| wins[0].clone());
        let wi = match_winfo_for_ax(p, &pick).unwrap_or_else(|| fallback_winfo(p, &n));
        (p, n, pick, wi)
    } else {
        // Frontmost app's main window.
        let p = frontmost_pid()
            .ok_or_else(|| err(ERR_INVALID, "no frontmost app — pass app or window_id"))?;
        let n = app_name_for_pid(p).unwrap_or_else(|| format!("pid {p}"));
        let app_ax = AXUIElement::application(p);
        let pick = app_ax
            .main_window()
            .ok()
            .or_else(|| app_ax.focused_window().ok())
            .or_else(|| ax_windows(&app_ax).into_iter().next())
            .ok_or_else(|| err(ERR_INVALID, format!("{n} has no observable windows")))?;
        let wi = match_winfo_for_ax(p, &pick).unwrap_or_else(|| fallback_winfo(p, &n));
        (p, n, pick, wi)
    };

    let _ = window_ax.set_messaging_timeout(2.0);
    let (nodes, truncated) = walk_ax(&window_ax, max_depth, max_elements);

    let mut elements = Vec::new();
    let mut lines = vec![format!("{app_name} — {}", ax_title(&window_ax))];
    for (i, node) in nodes.iter().enumerate() {
        let role = ax_attr_string(&node.element, "AXRole").unwrap_or_default();
        let title = ax_title(&node.element);
        let value = ax_value_string(&node.element);
        let (x, y, w, h) = element_frame(&node.element);
        let actions = ax_actions(&node.element);
        lines.push(format!(
            "  e{} {} '{}' [{:.0},{:.0} {:.0}x{:.0}]",
            i + 1,
            role,
            if title.len() > 60 { &title[..60] } else { &title },
            x, y, w, h
        ));
        elements.push(json!({
            "path": node.path,
            "role": role,
            "title": title.chars().take(200).collect::<String>(),
            "value": value.chars().take(200).collect::<String>(),
            "x": x, "y": y, "width": w, "height": h,
            "actions": actions.iter().take(8).cloned().collect::<Vec<_>>(),
        }));
    }
    let text: String = lines.join("\n").chars().take(50_000).collect();
    Ok(json!({
        "app_pid": pid,
        "app_name": app_name,
        "bundle_id": bundle_id_for_pid(pid),
        "window": {
            "window_id": winfo.window_id,
            "title": winfo.name,
            "x": winfo.x, "y": winfo.y,
            "width": winfo.w, "height": winfo.h,
        },
        "elements": elements,
        "truncated": truncated,
        "text": text,
    }))
}

fn screenshot(params: &Value) -> Result<Value> {
    let wid = params.get("window_id").and_then(Value::as_u64).map(|v| v as u32);
    if let Some(id) = wid {
        check_protected_window(id)?;
    }
    let (png, w, h) = capture_png(wid)?;
    use base64::Engine;
    Ok(json!({
        "png_base64": base64::engine::general_purpose::STANDARD.encode(&png),
        "width": w,
        "height": h,
    }))
}

fn act(params: &Value) -> Result<Value> {
    require_accessibility()?;
    let action = params
        .get("action")
        .cloned()
        .unwrap_or_else(|| json!({}));
    let atype = action
        .get("type")
        .and_then(Value::as_str)
        .ok_or_else(|| err(ERR_INVALID, "action.type is required"))?;

    let element_path: Option<Vec<u32>> = params
        .get("element")
        .and_then(|e| e.get("path"))
        .and_then(Value::as_array)
        .map(|a| a.iter().filter_map(Value::as_u64).map(|v| v as u32).collect());
    let fingerprint = params.get("element").and_then(|e| e.get("fingerprint")).cloned();
    let x = params.get("x").and_then(Value::as_f64);
    let y = params.get("y").and_then(Value::as_f64);
    let window_id = params.get("window_id").and_then(Value::as_u64).map(|v| v as u32);

    // ---- protected-surface enforcement (all input paths) ----
    if let Some(path) = element_path.clone() {
        // Element actions are scoped to their window — the window's owner
        // bundle decides protection.
        let wid = window_id.ok_or_else(|| {
            err(ERR_INVALID, "element actions require window_id context")
        })?;
        check_protected_window(wid)?;
        let (_pid, _name, _app, window_ax, _wi) = resolve_ax_window(wid)?;
        let el = resolve_ax_element(&window_ax, &path)?;
        if let Some(fp) = &fingerprint {
            fingerprint_matches(&el, fp)?;
        }
        return perform_element_action(&el, atype, &action);
    }
    match atype {
        "key" => {
            check_protected_keyboard()?;
            let keys: Vec<String> = action
                .get("keys")
                .and_then(Value::as_array)
                .map(|a| {
                    a.iter()
                        .filter_map(Value::as_str)
                        .map(String::from)
                        .collect()
                })
                .unwrap_or_default();
            if keys.is_empty() {
                return Err(err(ERR_INVALID, "key action requires 'keys'"));
            }
            perform_key_chord(&keys)?;
            return Ok(json!({"ok": true, "detail": "key chord delivered"}));
        }
        "click" | "scroll" | "press" => {
            let (px, py) = match (x, y) {
                (Some(a), Some(b)) => (a, b),
                _ => {
                    return Err(err(
                        ERR_INVALID,
                        format!("{atype} requires x/y coordinates without an element"),
                    ))
                }
            };
            check_protected_point(px, py)?;
            match atype {
                "click" => mouse_move_and_click(px, py),
                "press" => mouse_move_and_click(px, py),
                "scroll" => {
                    let dir = action
                        .get("direction")
                        .and_then(Value::as_str)
                        .unwrap_or("down");
                    let amount = action.get("amount").and_then(Value::as_i64).unwrap_or(3) as i32;
                    scroll_at(px, py, dir, amount);
                }
                _ => unreachable!(),
            }
            return Ok(json!({"ok": true, "detail": format!("{atype} delivered")}));
        }
        "set_text" => {
            return Err(err(ERR_INVALID, "set_text requires an element ref"));
        }
        _ => return Err(err(ERR_INVALID, format!("unknown action type {atype:?}"))),
    }
}

fn perform_element_action(el: &AXUIElement, atype: &str, action: &Value) -> Result<Value> {
    match atype {
        "press" => {
            ax_press_or_click(el)?;
            Ok(json!({"ok": true, "detail": "press delivered"}))
        }
        "click" => {
            ax_press_or_click(el)?;
            Ok(json!({"ok": true, "detail": "click delivered"}))
        }
        "set_text" => {
            let text = action
                .get("text")
                .and_then(Value::as_str)
                .ok_or_else(|| err(ERR_INVALID, "set_text requires 'text'"))?;
            set_ax_text(el, text)?;
            Ok(json!({"ok": true, "detail": "text set"}))
        }
        "scroll" => {
            let (x, y, w, h) = element_frame(el);
            if w <= 0.0 || h <= 0.0 {
                return Err(err(ERR_INVALID, "element has no frame to scroll"));
            }
            let dir = action
                .get("direction")
                .and_then(Value::as_str)
                .unwrap_or("down");
            let amount = action.get("amount").and_then(Value::as_i64).unwrap_or(3) as i32;
            scroll_at(x + w / 2.0, y + h / 2.0, dir, amount);
            Ok(json!({"ok": true, "detail": "scroll delivered"}))
        }
        _ => Err(err(ERR_INVALID, format!("unknown element action {atype:?}"))),
    }
}

fn release_held() {}
