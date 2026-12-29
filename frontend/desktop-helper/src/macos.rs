//! macOS desktop implementation — AXUIElement observation/action, CGEvent
//! input, CGWindowList capture, NSRunningApplication activation.
//!
//! AppKit lookups and OS calls run on the protocol thread. CGEvent posts go
//! to the HID session tap. Protected surfaces cover EVERY input
//! path (element, coordinate, keyboard) — ambiguity fails closed.

use std::collections::HashMap;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Mutex, MutexGuard, OnceLock};
use std::time::{Duration, Instant};

use accessibility::ui_element::AXUIElement;
use accessibility::AXAttribute;
use accessibility::AXUIElementAttributes;
use accessibility_sys as axsys;
use core_foundation::base::{CFType, TCFType};
use core_foundation::boolean::CFBoolean;
use core_foundation::dictionary::CFDictionary;
use core_foundation::number::CFNumber;
use core_foundation::string::CFString;
use core_graphics::access::ScreenCaptureAccess;
use core_graphics::display::CGDisplay;
use core_graphics::event::{
    CGEvent, CGEventFlags, CGEventTapLocation, CGEventType, CGKeyCode, CGMouseButton, KeyCode,
    ScrollEventUnit,
};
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
use url::Url;

use crate::{HelperError, Result};

const ERR_PERMISSION: &str = "permission_denied";
const ERR_PROTECTED: &str = "protected_target";
const ERR_STALE: &str = "stale_reference";
const ERR_INVALID: &str = "invalid_target";
const ERR_HELPER: &str = "helper_error";
const ERR_CANCELLED: &str = "cancelled";

/// Input loops call this between steps: once Stop lands, not one further
/// event is posted — queued and in-flight input alike is generation-invalidated.
fn check_input_interrupted() -> Result<()> {
    if crate::input_interrupted() {
        Err(err(
            ERR_CANCELLED,
            "input cancelled — desktop ownership was released",
        ))
    } else {
        Ok(())
    }
}

fn err(code: &'static str, msg: impl Into<String>) -> HelperError {
    HelperError::new(code, msg)
}

// ---------------------------------------------------------------- state ----

fn protected_bundles() -> Vec<String> {
    let mut set = vec![
        "com.caberos.desktop".to_string(),
        // The development-identity build is an operator UI too — protection
        // is not a property of which flavour is asking.
        "com.caberos.dev".to_string(),
    ];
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
    if v.instance_of::<CFBoolean>() {
        let b = unsafe { CFBoolean::wrap_under_get_rule(v.as_CFTypeRef() as _) };
        Some(if b == CFBoolean::true_value() {
            1.0
        } else {
            0.0
        })
    } else if v.instance_of::<CFNumber>() {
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
                dict_get(&bd, "X")
                    .and_then(|v| cf_to_f64(&v))
                    .unwrap_or(0.0),
                dict_get(&bd, "Y")
                    .and_then(|v| cf_to_f64(&v))
                    .unwrap_or(0.0),
                dict_get(&bd, "Width")
                    .and_then(|v| cf_to_f64(&v))
                    .unwrap_or(0.0),
                dict_get(&bd, "Height")
                    .and_then(|v| cf_to_f64(&v))
                    .unwrap_or(0.0),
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
            return Ok((
                pid,
                app_name_for_pid(pid).unwrap_or_else(|| format!("pid {pid}")),
            ));
        }
    }
    // Search on-screen windows' owners first, then all windows.
    let mut candidates: Vec<(i32, String)> = Vec::new();
    for w in window_list(kCGWindowListOptionAll) {
        if w.layer == 0 && !candidates.iter().any(|(p, _)| *p == w.owner_pid) {
            candidates.push((w.owner_pid, w.owner_name.clone()));
        }
    }
    // Rank by match quality — substring hits like "AutoFill (Microsoft
    // Teams)" must never win over the exact app, and window z-order must not
    // decide resolution. Exact name/bundle beats prefix beats substring.
    let mut best: Option<(u8, i32, String)> = None;
    for (pid, name) in candidates {
        let bundle = bundle_id_for_pid(pid).unwrap_or_default().to_lowercase();
        let lname = name.to_lowercase();
        let rank = if lname == needle || bundle == needle {
            0
        } else if lname.starts_with(&needle) || bundle.starts_with(&needle) {
            1
        } else if lname.contains(&needle) || bundle.contains(&needle) {
            2
        } else {
            continue;
        };
        let better = match &best {
            None => true,
            Some((r, _, _)) => rank < *r,
        };
        if better {
            best = Some((rank, pid, name));
        }
    }
    if let Some((_, pid, name)) = best {
        return Ok((pid, name));
    }
    // Exact-name fallback via NSRunningApplication list is skipped — window
    // owners cover every GUI app that can be observed anyway.
    Err(err(
        ERR_INVALID,
        format!("no running app matching {spec:?}"),
    ))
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

/// Title for the operator/model view: labels first, DOM id as last resort.
/// Windows use plain ax_title; this is only for walked content elements.
fn ax_display_title(el: &AXUIElement) -> String {
    let t = ax_title(el);
    if !t.is_empty() {
        return t;
    }
    let dom_id = ax_attr_string(el, "AXDOMIdentifier").unwrap_or_default();
    if dom_id.is_empty() {
        t
    } else {
        format!("#{dom_id}")
    }
}

fn ax_value_string(el: &AXUIElement) -> String {
    let Ok(v) = el.value() else {
        return String::new();
    };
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
fn walk_ax(root: &AXUIElement, max_depth: u32, max_elements: usize) -> (Vec<AxNode>, bool) {
    let mut nodes = Vec::new();
    let mut truncated = false;
    let mut visited = 0;
    let started = Instant::now();
    fn visit(
        el: &AXUIElement,
        path: Vec<u32>,
        depth: u32,
        max_depth: u32,
        bonus: u32,
        nodes: &mut Vec<AxNode>,
        truncated: &mut bool,
        max_elements: usize,
        visited: &mut usize,
        started: Instant,
    ) {
        *visited += 1;
        if nodes.len() >= max_elements
            || *visited > 4000
            || started.elapsed() > Duration::from_secs(3)
        {
            *truncated = true;
            return;
        }
        let _ = el.set_messaging_timeout(0.2);
        let role = ax_attr_string(el, "AXRole").unwrap_or_default();
        // Web elements without any aria-label often still carry a semantic
        // DOM id ("send-button") — ax_display_title surfaces it as "#id".
        // Class lists are deliberately not used — css-in-js makes them noise.
        let title = ax_display_title(el);
        let value = ax_value_string(el);
        let has_signal = !title.is_empty()
            || !value.is_empty()
            || ax_attr_string(el, "AXDescription").is_some()
            || !ax_actions(el).is_empty();
        let keep = !role.is_empty() && has_signal;
        let mut children = ax_children(el);
        // Web content is depth-independent of shell chrome: an AXWebArea
        // typically starts around depth 7, so a depth-8 budget would cut
        // off exactly where the real content begins. Entering a web area
        // grants its whole subtree extra allowance rather than forcing
        // callers to over-deepen everything around it.
        let child_bonus = if role == "AXWebArea" { bonus + 6 } else { bonus };
        if depth >= max_depth + bonus && !children.is_empty() {
            *truncated = true;
            children.clear();
        }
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
            visit(
                child,
                p,
                depth + 1,
                max_depth,
                child_bonus,
                nodes,
                truncated,
                max_elements,
                visited,
                started,
            );
            if *visited > 4000 || started.elapsed() > Duration::from_secs(3) {
                break;
            }
        }
    }
    visit(
        root,
        Vec::new(),
        0,
        max_depth,
        0,
        &mut nodes,
        &mut truncated,
        max_elements,
        &mut visited,
        started,
    );
    (nodes, truncated)
}

fn resolve_ax_window(window_id: u32) -> Result<(i32, String, AXUIElement, AXUIElement, WinInfo)> {
    let winfo = find_window(window_id).ok_or_else(|| {
        err(
            ERR_INVALID,
            format!("window {window_id} not found — re-observe"),
        )
    })?;
    let app_ax = AXUIElement::application(winfo.owner_pid);
    let wins = ax_windows(&app_ax);
    let mut candidates = Vec::new();
    for w in &wins {
        if ax_attr_string(w, "AXRole").as_deref() != Some("AXWindow") {
            continue;
        }
        let pos = ax_point(w, "AXPosition").unwrap_or((f64::MAX, f64::MAX));
        let size = ax_size(w).unwrap_or((0.0, 0.0));
        let title = ax_title(w);
        let score = (pos.0 - winfo.x).abs()
            + (pos.1 - winfo.y).abs()
            + (size.0 - winfo.w).abs()
            + (size.1 - winfo.h).abs()
            + if title == winfo.name || winfo.name.is_empty() {
                0.0
            } else {
                50.0
            };
        candidates.push((score, w.clone()));
    }
    let window_ax = unique_window_match(candidates).ok_or_else(|| {
        err(
            ERR_STALE,
            "window match is missing, changed or ambiguous — re-observe",
        )
    })?;
    Ok((
        winfo.owner_pid,
        winfo.owner_name.clone(),
        app_ax,
        window_ax,
        winfo,
    ))
}

fn resolve_ax_element(window_ax: &AXUIElement, path: &[u32]) -> Result<AXUIElement> {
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
        err(
            ERR_PROTECTED,
            "cannot determine frontmost app — refusing keyboard input",
        )
    })?;
    bundle_id_for_pid(pid).map(Some).ok_or_else(|| {
        err(
            ERR_PROTECTED,
            "cannot prove frontmost app — refusing keyboard input",
        )
    })
}

/// What a window needs before input may target it. Pure — unit-tested.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum WindowProtection {
    /// Evidence of the operator UI — refuse unconditionally.
    Refuse,
    /// Browser content: the document origin must be verified first.
    BrowserScan,
    /// No evidence of operator UI.
    Allow,
}

/// The dashboard's document title is "CaberOS"; browser windows carrying it
/// inherit it regardless of which browser renders the page. This check is
/// deliberately independent of browser classification — an unrecognised
/// browser is exactly where classification-dependent checks fail open.
fn caberos_window_title(title: &str) -> bool {
    let t = title.trim().to_lowercase();
    t == "caberos" || t.starts_with("caberos — ") || t.starts_with("caberos - ")
}

fn browser_owner(bundle: &str, owner_name: &str) -> bool {
    let bundle = bundle.to_lowercase();
    let name = owner_name.trim().to_lowercase();
    [
        "safari",
        "chrome",
        "chromium",
        "firefox",
        "edgemac",
        "thebrowser",
        "browsercompany",
        "brave",
        "opera",
        "vivaldi",
    ]
    .iter()
    .any(|s| bundle.contains(s))
        || [
            "dia",
            "arc",
            "orca",
            "microsoft edge",
            "brave browser",
            "opera",
            "vivaldi",
        ]
        .contains(&name.as_str())
}

fn window_protection(bundle: &str, owner_name: &str, title: &str) -> WindowProtection {
    if caberos_window_title(title) {
        return WindowProtection::Refuse;
    }
    if browser_owner(bundle, owner_name) {
        return WindowProtection::BrowserScan;
    }
    WindowProtection::Allow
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
    let wi = find_window(window_id).ok_or_else(|| err(ERR_STALE, "window closed — re-observe"))?;
    let bundle = bundle_id_for_pid(wi.owner_pid).unwrap_or_default();
    match window_protection(&bundle, &wi.owner_name, &wi.name) {
        WindowProtection::Refuse => {
            return Err(err(
                ERR_PROTECTED,
                "CaberOS operator UI is protected, including browser windows",
            ));
        }
        WindowProtection::Allow => return Ok(()),
        WindowProtection::BrowserScan => {}
    }
    {
        let (_, _, _, root, _) = resolve_ax_window(window_id)?;
        let _ = root.set_messaging_timeout(0.2);
        let started = Instant::now();
        let mut pending = vec![(root, 0)];
        let mut visited = 0;
        let mut saw_page = false;
        while let Some((el, depth)) = pending.pop() {
            visited += 1;
            if visited > 2000 || started.elapsed() > Duration::from_millis(750) {
                return Err(err(
                    ERR_PROTECTED,
                    "cannot verify browser page identity within bounds",
                ));
            }
            let _ = el.set_messaging_timeout(0.2);
            if ax_attr_string(&el, "AXRole").as_deref() == Some("AXWebArea") {
                // Read the document's URL, never an arbitrary text-field value.
                let url = el
                    .attribute(&AXAttribute::<CFType>::new(&CFString::new("AXURL")))
                    .ok()
                    .and_then(|v| {
                        if v.instance_of::<core_foundation::url::CFURL>() {
                            let u = unsafe {
                                core_foundation::url::CFURL::wrap_under_get_rule(
                                    v.as_CFTypeRef() as _
                                )
                            };
                            Some(u.get_string().to_string())
                        } else {
                            cf_to_string(&v)
                        }
                    });
                let url = url.filter(|s| Url::parse(s).is_ok()).ok_or_else(|| {
                    err(
                        ERR_PROTECTED,
                        "browser document URL unavailable — cannot exclude operator UI",
                    )
                })?;
                if protected_web_url(&url) {
                    return Err(err(ERR_PROTECTED, "CaberOS web origin is protected"));
                }
                saw_page = true;
                // The page's own title or values are not authority to permit input.
            }
            if depth < 25 {
                pending.extend(ax_children(&el).into_iter().map(|c| (c, depth + 1)));
            } else if !ax_children(&el).is_empty() {
                return Err(err(
                    ERR_PROTECTED,
                    "browser identity scan incomplete — refusing input",
                ));
            }
        }
        if !saw_page {
            return Err(err(
                ERR_PROTECTED,
                "browser document identity unavailable — use managed browser or ask operator",
            ));
        }
    }
    Ok(())
}

fn protected_web_url(value: &str) -> bool {
    let Ok(url) = Url::parse(value) else {
        return true;
    };
    let mut origins = vec![
        "http://localhost:5173".to_string(),
        "http://127.0.0.1:5173".to_string(),
        "http://[::1]:5173".to_string(),
        "http://localhost:8081".to_string(),
        "http://127.0.0.1:8081".to_string(),
        "http://[::1]:8081".to_string(),
        "tauri://localhost".to_string(),
        "http://tauri.localhost".to_string(),
    ];
    if let Ok(extra) = std::env::var("CABEROS_PROTECTED_WEB_ORIGINS") {
        origins.extend(
            extra
                .split(',')
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .map(String::from),
        );
    }
    origins.iter().filter_map(|s| Url::parse(s).ok()).any(|p| {
        p.scheme() == url.scheme()
            && p.host_str() == url.host_str()
            && p.port_or_known_default() == url.port_or_known_default()
    })
}

fn check_expected_window(params: &Value, wi: &WinInfo) -> Result<()> {
    let expected = params
        .get("expected_window")
        .ok_or_else(|| err(ERR_STALE, "missing observation window context — re-observe"))?;
    if expected.get("pid").and_then(Value::as_i64) != Some(wi.owner_pid as i64)
        || expected.get("title").and_then(Value::as_str) != Some(wi.name.as_str())
        || [("x", wi.x), ("y", wi.y), ("width", wi.w), ("height", wi.h)]
            .iter()
            .any(|(k, v)| {
                expected
                    .get(k)
                    .and_then(Value::as_f64)
                    .map(|e| !e.is_finite() || (e - v).abs() > 0.5)
                    .unwrap_or(true)
            })
    {
        return Err(err(
            ERR_STALE,
            "window identity or bounds changed — re-observe",
        ));
    }
    Ok(())
}

fn check_point_target(x: f64, y: f64, wi: &WinInfo) -> Result<()> {
    if !x.is_finite()
        || !y.is_finite()
        || x < wi.x
        || y < wi.y
        || x >= wi.x + wi.w
        || y >= wi.y + wi.h
    {
        return Err(err(ERR_PROTECTED, "point is outside the observed window"));
    }
    let hit = window_list(kCGWindowListOptionOnScreenOnly)
        .into_iter()
        .find(|w| x >= w.x && x < w.x + w.w && y >= w.y && y < w.y + w.h);
    if hit.as_ref().map(|w| w.window_id) != Some(wi.window_id) {
        return Err(err(
            ERR_STALE,
            "observed window is obscured at this point — re-observe",
        ));
    }
    check_protected_window(wi.window_id)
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
        "fn" | "function" => (
            KeyCode::FUNCTION,
            Some(CGEventFlags::CGEventFlagSecondaryFn),
        ),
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
                    b'a' => 0x00,
                    b's' => 0x01,
                    b'd' => 0x02,
                    b'f' => 0x03,
                    b'h' => 0x04,
                    b'g' => 0x05,
                    b'z' => 0x06,
                    b'x' => 0x07,
                    b'c' => 0x08,
                    b'v' => 0x09,
                    b'b' => 0x0B,
                    b'q' => 0x0C,
                    b'w' => 0x0D,
                    b'e' => 0x0E,
                    b'r' => 0x0F,
                    b'y' => 0x10,
                    b't' => 0x11,
                    b'1' => 0x12,
                    b'2' => 0x13,
                    b'3' => 0x14,
                    b'4' => 0x15,
                    b'6' => 0x16,
                    b'5' => 0x17,
                    b'=' => 0x18,
                    b'9' => 0x19,
                    b'7' => 0x1A,
                    b'-' => 0x1B,
                    b'8' => 0x1C,
                    b'0' => 0x1D,
                    b']' => 0x1E,
                    b'o' => 0x1F,
                    b'u' => 0x20,
                    b'[' => 0x21,
                    b'i' => 0x22,
                    b'p' => 0x23,
                    b'l' => 0x25,
                    b'j' => 0x26,
                    b'\'' => 0x27,
                    b'k' => 0x28,
                    b';' => 0x29,
                    b'\\' => 0x2A,
                    b',' => 0x2B,
                    b'/' => 0x2C,
                    b'n' => 0x2D,
                    b'm' => 0x2E,
                    b'.' => 0x2F,
                    b'`' => 0x32,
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
    check_input_interrupted()?;
    let source = CGEventSource::new(CGEventSourceStateID::HIDSystemState)
        .map_err(|_| err(ERR_HELPER, "cannot allocate keyboard event source"))?;
    // Allocate the release event before delivering the press.
    let up = CGEvent::new_keyboard_event(source.clone(), code, false)
        .map_err(|_| err(ERR_HELPER, "cannot allocate key release"))?;
    let down = CGEvent::new_keyboard_event(source, code, true)
        .map_err(|_| err(ERR_HELPER, "cannot allocate key press"))?;
    down.set_flags(flags);
    up.set_flags(flags);
    // Same serialization as mouse input: a stuck modifier key is the same
    // failure shape as a stuck mouse button.
    {
        let _guard = post_lock();
        check_input_interrupted()?;
        down.post(CGEventTapLocation::HID);
        up.post(CGEventTapLocation::HID);
    }
    Ok(())
}

fn cursor_position() -> Result<CGPoint> {
    let source = CGEventSource::new(CGEventSourceStateID::HIDSystemState)
        .map_err(|_| err(ERR_HELPER, "cannot allocate event source"))?;
    // A freshly allocated null event carries the current pointer location.
    let probe =
        CGEvent::new(source).map_err(|_| err(ERR_HELPER, "cannot allocate position probe"))?;
    Ok(probe.location())
}

fn ease_in_out_cubic(t: f64) -> f64 {
    if t < 0.5 {
        4.0 * t * t * t
    } else {
        1.0 - (-2.0 * t + 2.0_f64).powi(3) / 2.0
    }
}

/// Interpolated pointer path ending exactly at the target. Duration scales
/// with distance so long jumps read as deliberate movement, capped so batch
/// latency stays bounded. Pure — unit-tested without a window server.
fn glide_path(sx: f64, sy: f64, tx: f64, ty: f64) -> Vec<(f64, f64)> {
    let dx = tx - sx;
    let dy = ty - sy;
    let dist = (dx * dx + dy * dy).sqrt();
    if dist < 1.0 {
        return vec![(tx, ty)];
    }
    let duration_ms = (120.0 + dist * 0.25).min(400.0);
    let steps = ((duration_ms / 8.0).ceil() as u32).max(2);
    (1..=steps)
        .map(|i| {
            let t = i as f64 / steps as f64;
            let e = ease_in_out_cubic(t);
            (sx + dx * e, sy + dy * e)
        })
        .collect()
}

/// Move the pointer on a human-trackable glide instead of teleporting —
/// the operator can see where the agent is going, which is the only cursor
/// awareness possible on a single-pointer OS. Short hops jump directly.
fn smooth_mouse_move(x: f64, y: f64) -> Result<()> {
    let source = CGEventSource::new(CGEventSourceStateID::HIDSystemState)
        .map_err(|_| err(ERR_HELPER, "cannot allocate mouse event source"))?;
    let start = cursor_position()?;
    let dist = ((x - start.x).powi(2) + (y - start.y).powi(2)).sqrt();
    let path = if dist < 30.0 {
        vec![(x, y)]
    } else {
        glide_path(start.x, start.y, x, y)
    };
    let last = path.len().saturating_sub(1);
    for (i, (px, py)) in path.into_iter().enumerate() {
        check_input_interrupted()?;
        let mv = CGEvent::new_mouse_event(
            source.clone(),
            CGEventType::MouseMoved,
            CGPoint::new(px, py),
            CGMouseButton::Left,
        )
        .map_err(|_| err(ERR_HELPER, "cannot allocate mouse move"))?;
        mv.post(CGEventTapLocation::HID);
        if i < last {
            std::thread::sleep(std::time::Duration::from_millis(8));
        }
    }
    Ok(())
}

fn mouse_move_and_click(x: f64, y: f64) -> Result<()> {
    let source = CGEventSource::new(CGEventSourceStateID::HIDSystemState)
        .map_err(|_| err(ERR_HELPER, "cannot allocate mouse event source"))?;
    let point = CGPoint::new(x, y);
    let down = CGEvent::new_mouse_event(
        source.clone(),
        CGEventType::LeftMouseDown,
        point,
        CGMouseButton::Left,
    )
    .map_err(|_| err(ERR_HELPER, "cannot allocate mouse press"))?;
    let up = CGEvent::new_mouse_event(source, CGEventType::LeftMouseUp, point, CGMouseButton::Left)
        .map_err(|_| err(ERR_HELPER, "cannot allocate mouse release"))?;
    smooth_mouse_move(x, y)?;
    // The pair posts as one serialized unit: cleanup either precedes it
    // (and the in-lock re-check suppresses the down entirely) or follows
    // it — it can never slip between down and up.
    {
        let _guard = post_lock();
        check_input_interrupted()?;
        down.post(CGEventTapLocation::HID);
        up.post(CGEventTapLocation::HID);
    }
    Ok(())
}

/// Hold-release drag: press at the start, glide posting drag events so
/// apps read a real drag gesture, release at the end. Slower than a click
/// glide — drop targets need time to highlight.
fn mouse_drag(x1: f64, y1: f64, x2: f64, y2: f64) -> Result<()> {
    let source = CGEventSource::new(CGEventSourceStateID::HIDSystemState)
        .map_err(|_| err(ERR_HELPER, "cannot allocate mouse event source"))?;
    smooth_mouse_move(x1, y1)?;
    check_input_interrupted()?;
    let down = CGEvent::new_mouse_event(
        source.clone(),
        CGEventType::LeftMouseDown,
        CGPoint::new(x1, y1),
        CGMouseButton::Left,
    )
    .map_err(|_| err(ERR_HELPER, "cannot allocate mouse press"))?;
    // The down post is a critical section shared with cleanup: the flag is
    // set BEFORE the post, the interruption re-check happens INSIDE the
    // lock, and cleanup cannot slip an up underneath this down. Entering
    // after cleanup already ran means never posting the down at all.
    {
        let _guard = post_lock();
        check_input_interrupted()?;
        LEFT_MOUSE_HELD.store(true, Ordering::SeqCst);
        down.post(CGEventTapLocation::HID);
    }
    std::thread::sleep(std::time::Duration::from_millis(120));
    let mut interrupted = false;
    for (px, py) in glide_path(x1, y1, x2, y2) {
        if crate::input_interrupted() {
            interrupted = true;
            break;
        }
        let mv = CGEvent::new_mouse_event(
            source.clone(),
            CGEventType::LeftMouseDragged,
            CGPoint::new(px, py),
            CGMouseButton::Left,
        )
        .map_err(|_| err(ERR_HELPER, "cannot allocate drag move"))?;
        mv.post(CGEventTapLocation::HID);
        std::thread::sleep(std::time::Duration::from_millis(12));
    }
    // The button-up is safety input, not agent input: it is posted even
    // when the gesture was cancelled — a stuck button is worse.
    if !interrupted {
        std::thread::sleep(std::time::Duration::from_millis(80));
    }
    let pos = cursor_position().unwrap_or(CGPoint::new(x2, y2));
    let up = CGEvent::new_mouse_event(source, CGEventType::LeftMouseUp, pos, CGMouseButton::Left)
        .map_err(|_| err(ERR_HELPER, "cannot allocate mouse release"))?;
    up.post(CGEventTapLocation::HID);
    LEFT_MOUSE_HELD.store(false, Ordering::SeqCst);
    if interrupted {
        return Err(err(
            ERR_CANCELLED,
            "drag cancelled — desktop ownership was released",
        ));
    }
    Ok(())
}

fn scroll_at(x: f64, y: f64, direction: &str, amount: i32) -> Result<()> {
    let source = CGEventSource::new(CGEventSourceStateID::HIDSystemState)
        .map_err(|_| err(ERR_HELPER, "cannot allocate scroll event source"))?;
    // Move the pointer first — scroll wheel events go to the hover target.
    let amt = amount.max(1).min(50);
    let (w1, w2) = match direction {
        "up" => (amt, 0),
        "down" => (-amt, 0),
        "left" => (0, -amt),
        "right" => (0, amt),
        _ => return Err(err(ERR_INVALID, "unknown scroll direction")),
    };
    let ev = CGEvent::new_scroll_event(source, ScrollEventUnit::LINE, 2, w1, w2, 0)
        .map_err(|_| err(ERR_HELPER, "cannot allocate scroll event"))?;
    smooth_mouse_move(x, y)?;
    check_input_interrupted()?;
    ev.post(CGEventTapLocation::HID);
    Ok(())
}

fn ax_press_or_click(el: &AXUIElement) -> Result<()> {
    let actions = ax_actions(el);
    if actions.iter().any(|a| a == "AXPress") {
        // Recheck after every blocking lookup: validation latency is exactly
        // the window in which Stop lands — mutation is the point of no return.
        check_input_interrupted()?;
        el.perform_action(&CFString::new("AXPress"))
            .map_err(|e| err(ERR_HELPER, format!("AXPress failed: {e}")))?;
        return Ok(());
    }
    // No press action — click the element's center via CGEvent.
    let (x, y, w, h) = element_frame(el);
    if w <= 0.0 || h <= 0.0 {
        return Err(err(ERR_INVALID, "element has no actionable frame"));
    }
    mouse_move_and_click(x + w / 2.0, y + h / 2.0)
}

fn set_ax_text(el: &AXUIElement, text: &str) -> Result<()> {
    let subrole = ax_attr_string(el, "AXSubrole").unwrap_or_default();
    let role = ax_attr_string(el, "AXRole").unwrap_or_default();
    if subrole == "AXSecureTextField" || role == "AXSecureTextField" {
        return Err(err(
            ERR_INVALID,
            "refusing to type into a secure text field",
        ));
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
    check_input_interrupted()?;
    let set = unsafe {
        axsys::AXUIElementSetAttributeValue(
            el.as_concrete_TypeRef(),
            attr_name.as_concrete_TypeRef(),
            cf.as_concrete_TypeRef() as _,
        )
    };
    if set != axsys::kAXErrorSuccess {
        return Err(err(
            ERR_HELPER,
            format!("set AXValue failed (AXError {set})"),
        ));
    }
    Ok(())
}

fn fingerprint_matches(el: &AXUIElement, fp: &Value) -> Result<()> {
    let role = ax_attr_string(el, "AXRole").unwrap_or_default();
    // Must match what observe serialized — including the DOM-id fallback —
    // or DOM-named elements would falsely fail validation.
    let title = ax_display_title(el);
    let (x, y, w, h) = element_frame(el);
    let fp_role = fp.get("role").and_then(Value::as_str).unwrap_or("");
    let fp_title = fp.get("title").and_then(Value::as_str).unwrap_or("");
    let close = |a: f64, b: f64| (a - b).abs() <= 2.0;
    let fp_num = |k: &str| fp.get(k).and_then(Value::as_f64).unwrap_or(0.0);
    let title_ok = fp_title.is_empty() || title.starts_with(fp_title);
    if role != fp_role || !title_ok {
        return Err(err(
            ERR_STALE,
            "target changed since observation — re-observe",
        ));
    }
    if !(close(x, fp_num("x"))
        && close(y, fp_num("y"))
        && close(w, fp_num("w"))
        && close(h, fp_num("h")))
    {
        return Err(err(
            ERR_STALE,
            "target moved since observation — re-observe",
        ));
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
        let dest =
            CGImageDestinationCreateWithData(data, uti.as_concrete_TypeRef(), 1, std::ptr::null());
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

fn capture_png(window_id: Option<u32>) -> Result<(Vec<u8>, u32, u32, CGRect)> {
    let (bounds, list_opt, wid, img_opt) = if let Some(id) = window_id {
        let w = find_window(id)
            .ok_or_else(|| err(ERR_STALE, format!("window {id} no longer exists")))?;
        (
            CGRect::new(
                &CGPoint::new(w.x, w.y),
                &core_graphics::geometry::CGSize::new(w.w, w.h),
            ),
            kCGWindowListOptionIncludingWindow,
            id,
            kCGWindowImageBoundsIgnoreFraming | kCGWindowImageBestResolution,
        )
    } else {
        (
            CGDisplay::main().bounds(),
            kCGWindowListOptionAll,
            kCGNullWindowID,
            kCGWindowImageDefault,
        )
    };
    require_screen_recording()?;
    let image = CGDisplay::screenshot(bounds, list_opt, wid, img_opt).ok_or_else(|| {
        if ScreenCaptureAccess::default().preflight() {
            err(
                ERR_HELPER,
                "capture returned no image despite granted Screen Recording — refresh \
                 the target; capture may be unavailable for this window/display",
            )
        } else {
            err(
                ERR_PERMISSION,
                "screen capture failed — grant Screen Recording permission to CaberOS \
                 in System Settings → Privacy & Security → Screen Recording",
            )
        }
    })?;
    let png = cgimage_to_png(&image)?;
    Ok((png, image.width() as u32, image.height() as u32, bounds))
}

// --------------------------------------------------------------- dispatch ---

pub fn dispatch(method: &str, params: &Value) -> Result<Value> {
    match method {
        "initialize" => Ok(json!({"protocol": 2, "platform": "macos"})),
        "permissions" => permissions(),
        "list_apps" => list_apps(),
        "activate" => activate(params),
        "launch" => launch(params),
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
        // Test-only seam (CABEROS_HELPER_TEST_HOOKS=1): a slow stepwise
        // loop sharing the exact interruption machinery production input
        // uses — lets contract tests prove Stop semantics without posting
        // a single real input event.
        "_test_slow_input" if std::env::var_os("CABEROS_HELPER_TEST_HOOKS").is_some() => {
            let ms = params
                .get("ms")
                .and_then(Value::as_u64)
                .unwrap_or(1000)
                .min(10_000);
            for _ in 0..ms.div_ceil(20) {
                check_input_interrupted()?;
                std::thread::sleep(Duration::from_millis(20));
            }
            check_input_interrupted()?;
            Ok(json!({"ok": true, "slept_ms": ms}))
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

static ACCESSIBILITY_REQUESTED: AtomicBool = AtomicBool::new(false);
static SCREEN_RECORDING_REQUESTED: AtomicBool = AtomicBool::new(false);

/// macOS 27 removed self-service TCC prompts for Accessibility — the only
/// path left is a manual add in System Settings, so the denial guidance
/// must name that flow instead of claiming a request was shown.
fn macos_version() -> (isize, isize) {
    static VERSION: OnceLock<(isize, isize)> = OnceLock::new();
    *VERSION.get_or_init(|| {
        let v = objc2_foundation::NSProcessInfo::processInfo().operatingSystemVersion();
        (v.majorVersion, v.minorVersion)
    })
}

/// macOS 27 removed self-service TCC prompts — `AXIsProcessTrustedWithOptions`
/// returns without showing anything, so on 27+ the only honest guidance is a
/// manual add in System Settings. The pane was renamed again in 27.3, and
/// older releases keep the request-then-approve wording their prompt flow
/// actually supports.
fn denial_guidance(pre_27_message: &'static str) -> &'static str {
    let (major, minor) = macos_version();
    if major > 27 || (major == 27 && minor >= 3) {
        "macOS 27.3+ does not show permission prompts for this service — ask \
         the user to add the responsible app manually in System Settings → \
         Privacy & Security → System & App Protection Override, then retry."
    } else if major == 27 {
        "macOS 27 does not show permission prompts for this service — ask \
         the user to add the responsible app manually in System Settings → \
         Privacy & Security → Device Control and Data Access, then retry."
    } else {
        pre_27_message
    }
}

// Prompt on first use, not status reads. Never queue input behind human consent:
// a denied/pending grant returns to the caller, which must explicitly retry.
fn permission_granted(
    mut check: impl FnMut() -> bool,
    requested: &AtomicBool,
    request: impl FnOnce(),
) -> bool {
    if check() {
        return true;
    }
    if !requested.swap(true, Ordering::Relaxed) {
        request();
    }
    check()
}

fn require_accessibility() -> Result<()> {
    if permission_granted(
        || unsafe { axsys::AXIsProcessTrusted() },
        &ACCESSIBILITY_REQUESTED,
        || {
            let key = unsafe { CFString::wrap_under_get_rule(axsys::kAXTrustedCheckOptionPrompt) };
            let options = CFDictionary::from_CFType_pairs(&[(key, CFBoolean::true_value())]);
            unsafe { axsys::AXIsProcessTrustedWithOptions(options.as_concrete_TypeRef()) };
        },
    ) {
        Ok(())
    } else {
        Err(err(
            ERR_PERMISSION,
            denial_guidance(
                "Accessibility access was requested from macOS but is not granted yet. \
                 Ask the user to approve the responsible app/process, then retry. \
                 If no popup appears, use System Settings → Privacy & Security → Accessibility.",
            ),
        ))
    }
}

fn require_screen_recording() -> Result<()> {
    let access = ScreenCaptureAccess::default();
    if permission_granted(
        || access.preflight(),
        &SCREEN_RECORDING_REQUESTED,
        || {
            access.request();
        },
    ) {
        Ok(())
    } else {
        Err(err(
            ERR_PERMISSION,
            denial_guidance(
                "Screen Recording access was requested from macOS but is not granted yet. \
                 Ask the user to approve the responsible app/process, then retry. \
                 If no popup appears, use System Settings → Privacy & Security → Screen Recording.",
            ),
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
    // Resolution is blocking — ownership can die underneath it. Activation
    // is a desktop mutation; recheck at the point of no return.
    check_input_interrupted()?;
    let ok = app.activateWithOptions(NSApplicationActivationOptions::empty());
    if !ok {
        return Err(err(ERR_HELPER, format!("could not activate {name}")));
    }
    Ok(json!({"ok": true, "activated": name, "pid": pid}))
}

fn launch(params: &Value) -> Result<Value> {
    let spec = params
        .get("app")
        .and_then(Value::as_str)
        .ok_or_else(|| err(ERR_INVALID, "launch requires 'app'"))?;
    let name = spec.trim();
    if name.is_empty() || name.len() > 200 || name.contains(['/', '\\', '\0']) {
        return Err(err(ERR_INVALID, "launch requires a plain application name"));
    }
    // Already running? Then launch is activate — same result, no duplicate.
    if let Ok((pid, running_name)) = resolve_app(spec) {
        let app = NSRunningApplication::runningApplicationWithProcessIdentifier(pid)
            .ok_or_else(|| err(ERR_HELPER, format!("app {running_name} vanished")))?;
        check_input_interrupted()?;
        app.activateWithOptions(NSApplicationActivationOptions::empty());
        return Ok(json!({"ok": true, "launched": running_name, "pid": pid, "already_running": true}));
    }
    check_input_interrupted()?;
    let status = std::process::Command::new("/usr/bin/open")
        .arg("-a")
        .arg(name)
        .status()
        .map_err(|e| err(ERR_HELPER, format!("could not run open(1): {e}")))?;
    if !status.success() {
        return Err(err(
            ERR_INVALID,
            format!("no application named {name:?} — check the exact macOS app name"),
        ));
    }
    for _ in 0..20 {
        std::thread::sleep(std::time::Duration::from_millis(250));
        if crate::input_interrupted() {
            // open(1) already succeeded — the launch is undispatchably
            // accepted and cancellation cannot retroactively undispatch
            // it. What Stop actually cut short is VERIFICATION, so report
            // honest uncertainty rather than a cancelled lie.
            return Ok(json!({
                "ok": true,
                "launched": name,
                "accepted": true,
                "verified": false,
                "detail": "launch accepted but unverified — ownership released before the process appeared",
            }));
        }
        if let Ok((pid, running_name)) = resolve_app(spec) {
            return Ok(json!({"ok": true, "launched": running_name, "pid": pid}));
        }
    }
    // open(1) succeeded but nothing appeared — honest weirdness, not a hang
    Err(err(
        ERR_HELPER,
        format!("{name} accepted the launch but no process appeared — the app may be starting slowly; retry activate"),
    ))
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
    if ax_attr_string(window_ax, "AXRole").as_deref() != Some("AXWindow") {
        return None;
    }
    let (x, y) = ax_point(window_ax, "AXPosition").unwrap_or((f64::MAX, f64::MAX));
    let (w, h) = ax_size(window_ax).unwrap_or((0.0, 0.0));
    let title = ax_title(window_ax);
    closest_winfo(windows_for_pid(pid), x, y, w, h, &title)
}

fn closest_winfo(
    candidates: Vec<WinInfo>,
    x: f64,
    y: f64,
    w: f64,
    h: f64,
    title: &str,
) -> Option<WinInfo> {
    if ![x, y, w, h].iter().all(|v| v.is_finite()) || w <= 0.0 || h <= 0.0 {
        return None;
    }
    unique_window_match(
        candidates
            .into_iter()
            .map(|wi| (winfo_score(&wi, x, y, w, h, title), wi))
            .collect(),
    )
}

fn unique_window_match<T>(mut candidates: Vec<(f64, T)>) -> Option<T> {
    candidates.sort_by(|a, b| a.0.total_cmp(&b.0));
    let mut ranked = candidates.into_iter();
    let (score, best) = ranked.next()?;
    // Four frame coordinates tolerate at most two points each in aggregate.
    if !score.is_finite()
        || score > 8.0
        || ranked
            .next()
            .map(|(second, _)| second - score <= 0.5)
            .unwrap_or(false)
    {
        return None;
    }
    Some(best)
}

fn observe(params: &Value) -> Result<Value> {
    require_accessibility()?;
    // Ask Chromium/Electron to publish their full AX tree. This enables
    // accessibility reporting, not OS permission or application authority.
    let prepare = |pid| {
        let ax = AXUIElement::application(pid);
        let _ = ax.set_messaging_timeout(0.2);
        for name in ["AXManualAccessibility", "AXEnhancedUserInterface"] {
            unsafe {
                axsys::AXUIElementSetAttributeValue(
                    ax.as_concrete_TypeRef(),
                    CFString::new(name).as_concrete_TypeRef(),
                    CFBoolean::true_value().as_CFTypeRef(),
                );
            }
        }
    };
    if let Some(spec) = params.get("app").and_then(Value::as_str) {
        prepare(resolve_app(spec)?.0);
    } else if let Some(wid) = params.get("window_id").and_then(Value::as_u64) {
        if let Some(w) = find_window(wid as u32) {
            prepare(w.owner_pid);
        }
    } else if let Some(pid) = frontmost_pid() {
        prepare(pid);
    }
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

    let (pid, app_name, window_ax, winfo) =
        if let Some(wid) = params.get("window_id").and_then(Value::as_u64) {
            let (p, n, _app, wax, wi) = resolve_ax_window(wid as u32)?;
            (p, n, wax, wi)
        } else if let Some(spec) = params.get("app").and_then(Value::as_str) {
            let (p, n) = resolve_app(spec)?;
            let app_ax = AXUIElement::application(p);
            let wins = ax_windows(&app_ax);
            if wins.is_empty() {
                return Err(err(ERR_INVALID, format!("{n} has no observable windows")));
            }
            // Prefer main → focused → first, but only accept picks that are
            // actual AX windows — Chromium apps sometimes report the
            // application root or a thin overlay as "main", and accepting
            // that blindly is how observations ended up reading title bars.
            let valid = |w: &AXUIElement| {
                ax_attr_string(w, "AXRole").as_deref() == Some("AXWindow")
                    && ax_size(w).map(|(wd, ht)| wd > 50.0 && ht > 50.0).unwrap_or(false)
            };
            let pick = app_ax
                .main_window()
                .ok()
                .filter(|w| valid(w))
                .or_else(|| app_ax.focused_window().ok().filter(|w| valid(w)))
                .or_else(|| wins.iter().find(|w| valid(w)).cloned())
                .unwrap_or_else(|| wins[0].clone());
            let wi = match_winfo_for_ax(p, &pick).ok_or_else(|| {
                err(
                    ERR_STALE,
                    "cannot match AX window to desktop window — refresh apps and select window_id",
                )
            })?;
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
            let wi = match_winfo_for_ax(p, &pick).ok_or_else(|| {
                err(
                    ERR_STALE,
                    "cannot match AX window to desktop window — refresh apps and select window_id",
                )
            })?;
            (p, n, pick, wi)
        };

    let _ = window_ax.set_messaging_timeout(0.2);
    let mut nodes_truncated = walk_ax(&window_ax, max_depth, max_elements);
    // Chromium/Electron populate the tree lazily after first contact: the
    // initial walk can return chrome-only even though content is on its way.
    // Retry once after a short settle — but only when thin, so rich reads
    // and genuinely minimal apps never pay for it.
    if nodes_truncated.0.len() < 10 {
        std::thread::sleep(Duration::from_millis(250));
        let retry = walk_ax(&window_ax, max_depth, max_elements);
        if retry.0.len() > nodes_truncated.0.len() {
            nodes_truncated = retry;
        }
    }
    let (nodes, truncated) = nodes_truncated;

    let mut elements = Vec::new();
    let mut lines = vec![format!("{app_name} — {}", ax_title(&window_ax))];
    for (i, node) in nodes.iter().enumerate() {
        let role = ax_attr_string(&node.element, "AXRole").unwrap_or_default();
        let title = ax_display_title(&node.element);
        let value = ax_value_string(&node.element);
        let (x, y, w, h) = element_frame(&node.element);
        let actions = ax_actions(&node.element);
        lines.push(format!(
            "  e{} {} '{}' [{:.0},{:.0} {:.0}x{:.0}]",
            i + 1,
            role,
            title.chars().take(60).collect::<String>(),
            x,
            y,
            w,
            h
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
    let wid = params
        .get("window_id")
        .and_then(Value::as_u64)
        .map(|v| v as u32);
    if let Some(id) = wid {
        if window_owner_bundle(id)?
            .as_deref()
            .map(is_protected)
            .unwrap_or(true)
        {
            return Err(err(ERR_PROTECTED, "CaberOS native window is protected"));
        }
    }
    let (png, w, h, bounds) = capture_png(wid)?;
    use base64::Engine;
    Ok(json!({
        "png_base64": base64::engine::general_purpose::STANDARD.encode(&png),
        "width": w,
        "height": h,
        "bounds": {
            "x": bounds.origin.x, "y": bounds.origin.y,
            "width": bounds.size.width, "height": bounds.size.height,
        },
    }))
}

fn act(params: &Value) -> Result<Value> {
    require_accessibility()?;
    let action = params.get("action").cloned().unwrap_or_else(|| json!({}));
    let atype = action
        .get("type")
        .and_then(Value::as_str)
        .ok_or_else(|| err(ERR_INVALID, "action.type is required"))?;

    let element_path: Option<Vec<u32>> = params
        .get("element")
        .and_then(|e| e.get("path"))
        .and_then(Value::as_array)
        .map(|a| {
            a.iter()
                .filter_map(Value::as_u64)
                .map(|v| v as u32)
                .collect()
        });
    let fingerprint = params
        .get("element")
        .and_then(|e| e.get("fingerprint"))
        .cloned();
    let x = params.get("x").and_then(Value::as_f64);
    let y = params.get("y").and_then(Value::as_f64);
    let window_id = params
        .get("window_id")
        .and_then(Value::as_u64)
        .map(|v| v as u32);
    let wid = window_id.ok_or_else(|| err(ERR_INVALID, "actions require an observed window"))?;
    let wi = find_window(wid).ok_or_else(|| err(ERR_STALE, "window closed — re-observe"))?;
    check_input_interrupted()?;
    check_expected_window(params, &wi)?;
    check_protected_window(wid)?;

    // ---- protected-surface enforcement (all input paths) ----
    if let Some(path) = element_path.clone() {
        // Element actions are scoped to their window — the window's owner
        // bundle decides protection.
        let wid = window_id
            .ok_or_else(|| err(ERR_INVALID, "element actions require window_id context"))?;
        check_protected_window(wid)?;
        let (_pid, _name, _app, window_ax, _wi) = resolve_ax_window(wid)?;
        let el = resolve_ax_element(&window_ax, &path)?;
        if let Some(fp) = &fingerprint {
            fingerprint_matches(&el, fp)?;
        }
        if atype == "scroll"
            || ((atype == "click" || atype == "press")
                && !ax_actions(&el).iter().any(|a| a == "AXPress"))
        {
            let (x, y, w, h) = element_frame(&el);
            check_point_target(x + w / 2.0, y + h / 2.0, &wi)?;
        }
        if atype == "drag" {
            let (x, y, w, h) = element_frame(&el);
            if w <= 0.0 || h <= 0.0 {
                return Err(err(ERR_INVALID, "element has no frame to drag from"));
            }
            check_point_target(x + w / 2.0, y + h / 2.0, &wi)?;
            // the drop point is as much input as the grab — validate both
            if let (Some(tx), Some(ty)) = (
                action.get("to_x").and_then(Value::as_f64),
                action.get("to_y").and_then(Value::as_f64),
            ) {
                check_point_target(tx, ty, &wi)?;
            }
        }
        return perform_element_action(&el, atype, &action);
    }
    match atype {
        "key" => {
            check_protected_keyboard()?;
            if frontmost_pid() != Some(wi.owner_pid) {
                return Err(err(
                    ERR_STALE,
                    "observed app is not frontmost — activate and re-observe",
                ));
            }
            let app_ax = AXUIElement::application(wi.owner_pid);
            let focused = app_ax.focused_window().map_err(|_| {
                err(
                    ERR_STALE,
                    "cannot prove focused window — refusing keyboard input",
                )
            })?;
            let focused_id = match_winfo_for_ax(wi.owner_pid, &focused).map(|w| w.window_id);
            if focused_id != Some(wid) {
                return Err(err(ERR_STALE, "another window is focused — re-observe"));
            }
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
        "drag" => {
            let (sx, sy) = match (x, y) {
                (Some(a), Some(b)) => (a, b),
                _ => return Err(err(ERR_INVALID, "drag requires x/y start without an element")),
            };
            let ex = action.get("to_x").and_then(Value::as_f64);
            let ey = action.get("to_y").and_then(Value::as_f64);
            let (tx, ty) = match (ex, ey) {
                (Some(a), Some(b)) => (a, b),
                _ => return Err(err(ERR_INVALID, "drag requires to_x/to_y end point")),
            };
            check_point_target(sx, sy, &wi)?;
            check_point_target(tx, ty, &wi)?;
            mouse_drag(sx, sy, tx, ty)?;
            return Ok(json!({"ok": true, "detail": "drag delivered"}));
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
            check_point_target(px, py, &wi)?;
            match atype {
                "click" => mouse_move_and_click(px, py)?,
                "press" => mouse_move_and_click(px, py)?,
                "scroll" => {
                    let dir = action
                        .get("direction")
                        .and_then(Value::as_str)
                        .unwrap_or("down");
                    let amount = action.get("amount").and_then(Value::as_i64).unwrap_or(3) as i32;
                    scroll_at(px, py, dir, amount)?;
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
        "drag" => {
            let (x, y, w, h) = element_frame(el);
            let ex = action.get("to_x").and_then(Value::as_f64);
            let ey = action.get("to_y").and_then(Value::as_f64);
            let (tx, ty) = match (ex, ey) {
                (Some(a), Some(b)) => (a, b),
                _ => return Err(err(ERR_INVALID, "drag requires to_x/to_y end point")),
            };
            mouse_drag(x + w / 2.0, y + h / 2.0, tx, ty)?;
            Ok(json!({"ok": true, "detail": "drag delivered"}))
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
            scroll_at(x + w / 2.0, y + h / 2.0, dir, amount)?;
            Ok(json!({"ok": true, "detail": "scroll delivered"}))
        }
        _ => Err(err(
            ERR_INVALID,
            format!("unknown element action {atype:?}"),
        )),
    }
}

/// Held-input truth: the left mouse button is the only input this process
/// ever holds across time (during drags). Keys are never held — chords post
/// down+up as one atomic pair.
static LEFT_MOUSE_HELD: AtomicBool = AtomicBool::new(false);

/// Serializes every down/up post pair across worker and cleanup threads.
/// Without it there is no happens-before between the worker's mouse-down
/// and cleanup's recovery mouse-up: preempted between flag-store and post,
/// the worker's down can reach the window server AFTER the recovery up —
/// a stuck button with correct-looking flags. The mutex alone is not
/// sufficient either: the worker must re-check interruption INSIDE it, or
/// a post-cleanup entry would still post a down nobody ever matches.
static INPUT_POST_MUTEX: Mutex<()> = Mutex::new(());

fn post_lock() -> MutexGuard<'static, ()> {
    // A poisoned lock means a worker panicked mid-post; the flag — not the
    // lock — is the held-input truth, so recovering is safe here.
    INPUT_POST_MUTEX.lock().unwrap_or_else(|e| e.into_inner())
}

/// Release anything held, best-effort. Called from the reader thread the
/// instant release_input/shutdown arrives — while input is still executing
/// on the worker — so a cancelled drag can never leave the button stuck.
/// An extra mouse-up is harmless; a missing one is a stuck cursor.
pub fn release_held_input_now() {
    // Serialized with the worker's down post: either the down already
    // reached the window server (and this up correctly follows it) or the
    // worker is still outside its critical section — where its in-lock
    // interruption re-check now guarantees the down never posts at all.
    let _guard = post_lock();
    if LEFT_MOUSE_HELD.swap(false, Ordering::SeqCst) {
        let Ok(pos) = cursor_position() else { return };
        let Ok(source) = CGEventSource::new(CGEventSourceStateID::HIDSystemState) else {
            return;
        };
        if let Ok(up) =
            CGEvent::new_mouse_event(source, CGEventType::LeftMouseUp, pos, CGMouseButton::Left)
        {
            up.post(CGEventTapLocation::HID);
        }
    }
}

fn release_held() {
    release_held_input_now();
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn caberos_titles_refuse_input_in_any_application() {
        // The title check is browser-independent: whatever renders the
        // operator UI carries its document title — including browsers the
        // classifier does not know, and non-browser apps alike.
        for (bundle, name) in [
            ("com.brave.Browser", "Brave Browser"),
            ("com.vivaldi.Vivaldi", "Vivaldi"),
            ("com.opera.Opera", "Opera"),
            ("com.apple.TextEdit", "TextEdit"),
            ("com.unknown.FutureBrowser", "NewBrowser"),
        ] {
            for title in ["CaberOS", "caberos", "CaberOS — Settings", "CaberOS - Google Chrome"] {
                assert_eq!(
                    window_protection(bundle, name, title),
                    WindowProtection::Refuse,
                    "{name} window titled {title:?} must refuse input",
                );
            }
        }
    }

    #[test]
    fn unrecognised_browser_content_requires_origin_verification() {
        // Brave, Opera and Vivaldi previously matched no classifier fragment,
        // so neither the title check nor the document-origin scan ever ran —
        // protection failed open exactly where identity was unverifiable.
        for (bundle, name) in [
            ("com.brave.Browser", "Brave Browser"),
            ("com.vivaldi.Vivaldi", "Vivaldi"),
            ("com.opera.Opera", "Opera"),
            ("com.google.Chrome", "Google Chrome"),
            ("com.apple.Safari", "Safari"),
        ] {
            assert_eq!(
                window_protection(bundle, name, "Example Page"),
                WindowProtection::BrowserScan,
                "{name} content must verify its document origin before input",
            );
        }
    }

    #[test]
    fn ordinary_windows_need_no_identity_scan() {
        assert_eq!(
            window_protection("com.apple.TextEdit", "TextEdit", "notes.txt"),
            WindowProtection::Allow,
        );
    }

    #[test]
    fn denied_permission_requests_once_without_claiming_a_grant() {
        let requested = AtomicBool::new(false);
        let count = std::cell::Cell::new(0);
        for _ in 0..3 {
            assert!(!permission_granted(
                || false,
                &requested,
                || count.set(count.get() + 1)
            ));
        }
        assert_eq!(count.get(), 1);
    }

    #[test]
    fn granted_permission_never_prompts_and_later_approval_is_rechecked() {
        let requested = AtomicBool::new(false);
        assert!(permission_granted(
            || true,
            &requested,
            || panic!("already granted")
        ));
        assert!(!requested.load(Ordering::Relaxed));
        assert!(!permission_granted(|| false, &requested, || {}));
        assert!(permission_granted(
            || true,
            &requested,
            || panic!("must not prompt again")
        ));
    }

    #[test]
    fn permission_requests_are_independent_and_recheck_after_request() {
        let ax_requested = AtomicBool::new(false);
        let screen_requested = AtomicBool::new(false);
        let granted = std::cell::Cell::new(false);
        assert!(permission_granted(
            || granted.get(),
            &ax_requested,
            || granted.set(true)
        ));
        assert!(!permission_granted(|| false, &screen_requested, || {}));
        assert!(screen_requested.load(Ordering::Relaxed));
    }

    #[test]
    #[ignore = "read-only live capture; requires Finder and Screen Recording permission"]
    fn live_window_capture() {
        let Ok((pid, _)) = resolve_app("Finder") else {
            panic!("Finder not found")
        };
        let root = AXUIElement::application(pid).main_window().unwrap();
        let wi = match_winfo_for_ax(pid, &root).expect("unambiguous Finder window");
        match capture_png(Some(wi.window_id)) {
            Ok((png, w, h, _)) => assert!(!png.is_empty() && w > 0 && h > 0),
            Err(e) => panic!("capture failed: {}", e.message),
        }
    }

    #[test]
    #[ignore = "read-only live AX check; requires Finder and Accessibility permission"]
    fn live_main_window_is_not_application_root() {
        let Ok((pid, _)) = resolve_app("Finder") else {
            panic!("Finder not found")
        };
        let app = AXUIElement::application(pid);
        let root = app.main_window().unwrap();
        assert_eq!(ax_attr_string(&root, "AXRole").as_deref(), Some("AXWindow"));
        let Ok(out) = observe(&json!({"app": "Finder", "max_depth": 2, "max_elements": 8})) else {
            panic!("live observation failed")
        };
        assert_eq!(out["elements"][0]["role"], "AXWindow");
        root.set_messaging_timeout(0.2).unwrap();
        assert_eq!(ax_attr_string(&root, "AXRole").as_deref(), Some("AXWindow"));
    }

    #[test]
    fn glide_path_ends_exactly_on_target() {
        let path = glide_path(100.0, 100.0, 500.0, 300.0);
        assert!(path.len() >= 2);
        let last = path.last().unwrap();
        assert_eq!(*last, (500.0, 300.0));
    }

    #[test]
    fn glide_path_is_bounded_for_long_jumps() {
        let path = glide_path(0.0, 0.0, 3000.0, 2000.0);
        // 400ms cap at ~8ms per step — latency stays bounded for batches.
        assert!(path.len() <= 52, "got {} steps", path.len());
    }

    #[test]
    fn glide_path_degenerate_for_same_point() {
        assert_eq!(glide_path(10.0, 10.0, 10.0, 10.0), vec![(10.0, 10.0)]);
    }

    #[test]
    fn ease_in_out_cubic_endpoints_and_midpoint() {
        assert_eq!(ease_in_out_cubic(0.0), 0.0);
        assert_eq!(ease_in_out_cubic(1.0), 1.0);
        assert_eq!(ease_in_out_cubic(0.5), 0.5);
        // Ease-in: the first half of time covers less than half the distance.
        assert!(ease_in_out_cubic(0.25) < 0.25);
        assert!(ease_in_out_cubic(0.75) > 0.75);
    }

    #[test]
    fn glide_path_moves_monotonic_in_time_fraction() {
        let path = glide_path(0.0, 0.0, 400.0, 0.0);
        let mut prev = -1.0;
        for (x, _) in &path {
            assert!(*x > prev, "x must progress monotonically toward target");
            prev = *x;
        }
    }

    #[test]
    fn window_visibility_accepts_core_foundation_booleans() {
        let visible =
            unsafe { CFType::wrap_under_get_rule(CFBoolean::true_value().as_CFTypeRef()) };
        let hidden =
            unsafe { CFType::wrap_under_get_rule(CFBoolean::false_value().as_CFTypeRef()) };
        assert_eq!(cf_to_f64(&visible), Some(1.0));
        assert_eq!(cf_to_f64(&hidden), Some(0.0));
    }

    fn window() -> WinInfo {
        WinInfo {
            window_id: 7,
            owner_pid: 42,
            owner_name: "Test".into(),
            name: "Document".into(),
            layer: 0,
            x: -100.0,
            y: 33.0,
            w: 800.0,
            h: 600.0,
            on_screen: true,
        }
    }

    #[test]
    fn window_matching_rejects_auxiliary_or_missing_geometry() {
        let mut auxiliary = window();
        auxiliary.h = 33.0;
        assert!(closest_winfo(vec![auxiliary], -100.0, 33.0, 800.0, 600.0, "Document").is_none());
        assert!(closest_winfo(vec![window()], f64::MAX, f64::MAX, 0.0, 0.0, "").is_none());
        assert!(closest_winfo(
            vec![window(), window()],
            -100.0,
            33.0,
            800.0,
            600.0,
            "Document"
        )
        .is_none());
        assert_eq!(
            closest_winfo(vec![window()], -100.0, 33.0, 800.0, 600.0, "Document")
                .map(|w| w.window_id),
            Some(7),
        );
    }

    #[test]
    fn web_origin_protection_uses_parsed_origin_not_substrings() {
        assert!(protected_web_url(
            "http://localhost:5173/agents/caber?tab=approvals"
        ));
        assert!(protected_web_url("http://127.0.0.1:8081/"));
        assert!(!protected_web_url("https://outlook.office.com/calendar"));
        assert!(!protected_web_url("http://localhost.evil.example:5173/"));
        assert!(!protected_web_url("http://localhost:5173@evil.example/"));
    }

    #[test]
    fn observed_identity_and_retina_point_bounds_are_required() {
        let wi = window();
        let mut params = json!({"expected_window": {
            "pid": 42, "title": "Document", "x": -100, "y": 33, "width": 800, "height": 600
        }});
        assert!(check_expected_window(&params, &wi).is_ok());
        params["expected_window"]["x"] = json!(0);
        assert!(check_expected_window(&params, &wi).is_err());
        params["expected_window"]["x"] = json!(-100);
        params["expected_window"]["pid"] = json!(99);
        assert!(check_expected_window(&params, &wi).is_err());
        // Outside points fail without enumerating windows or posting input.
        assert!(check_point_target(1600.0, 1200.0, &wi).is_err());
        assert!(check_point_target(f64::NAN, 40.0, &wi).is_err());
    }
}
