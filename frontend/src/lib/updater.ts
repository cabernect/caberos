import { useSyncExternalStore } from "react";

/**
 * Auto-update utilities for CaberOS desktop.
 *
 * Uses the Tauri v2 updater plugin to check for, download, and install
 * signed updates from GitHub releases. The updater signing key is not stored
 * in GitHub; it is used by the release workflow to sign update archives.
 */

export interface UpdateInfo {
  available: boolean;
  currentVersion: string;
  latestVersion?: string;
  notes?: string;
  downloadUrl?: string;
}

export type UpdateStatus = "idle" | "checking" | "available" | "downloading" | "installing" | "ready" | "up-to-date" | "error";

export interface UpdaterState {
  info: UpdateInfo | null;
  status: UpdateStatus;
  progress: { downloaded?: number; total?: number };
  error: string;
}

const initialState: UpdaterState = { info: null, status: "idle", progress: {}, error: "" };
let state = initialState;
let pendingCheck: Promise<UpdateInfo> | null = null;
const listeners = new Set<() => void>();

function setState(next: Partial<UpdaterState>) {
  state = { ...state, ...next };
  listeners.forEach((listener) => listener());
}

function subscribe(listener: () => void) {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

function getSnapshot() {
  return state;
}

export function useUpdater(): UpdaterState {
  return useSyncExternalStore(subscribe, getSnapshot, getSnapshot);
}

/**
 * Check if we're running inside the Tauri desktop shell.
 */
export function isDesktopMode(): boolean {
  return typeof window !== "undefined" && "__TAURI_INTERNALS__" in window;
}

/**
 * Check for available updates using the Tauri updater plugin.
 */
export async function checkForUpdates(): Promise<UpdateInfo> {
  if (!isDesktopMode()) return { available: false, currentVersion: "web" };

  const updater = await import("@tauri-apps/plugin-updater");
  const update = await updater.check();
  if (update) {
    try {
      return {
        available: true,
        currentVersion: update.currentVersion,
        latestVersion: update.version,
        notes: update.body,
      };
    } finally {
      await update.close();
    }
  }

  const app = await import("@tauri-apps/api/app");
  return { available: false, currentVersion: await app.getVersion() };
}

export function refreshUpdates(): Promise<UpdateInfo> {
  if (pendingCheck) return pendingCheck;
  if (["downloading", "installing", "ready"].includes(state.status)) {
    return Promise.resolve(state.info ?? { available: false, currentVersion: "unknown" });
  }
  setState({ status: "checking", error: "" });
  pendingCheck = (async () => {
    try {
      const info = await checkForUpdates();
      setState({ info, status: info.available ? "available" : "up-to-date" });
      return info;
    } catch (error) {
      setState({ status: "error", error: String(error) });
      throw error;
    } finally {
      pendingCheck = null;
    }
  })();
  return pendingCheck;
}

/**
 * Download and install the update without restarting the app.
 * The UI shows the ready state and lets the user choose when to relaunch.
 */
export async function downloadAndInstallUpdate(): Promise<void> {
  if (!isDesktopMode()) throw new Error("Auto-update is only available in desktop mode");
  if (pendingCheck) await pendingCheck;
  if (["downloading", "installing", "ready"].includes(state.status)) return;

  let downloaded = 0;
  let total = 0;
  setState({ status: "downloading", progress: {}, error: "" });
  try {
    const updater = await import("@tauri-apps/plugin-updater");
    const update = await updater.check();
    if (!update) throw new Error("No update available");
    try {
      await update.downloadAndInstall((event) => {
        switch (event.event) {
          case "Started":
            total = event.data.contentLength ?? 0;
            setState({ progress: { total, downloaded: 0 } });
            break;
          case "Progress":
            downloaded += event.data.chunkLength;
            setState({ progress: { total, downloaded } });
            break;
          case "Finished":
            setState({ status: "installing", progress: { total, downloaded: total } });
            break;
        }
      });
    } finally {
      await update.close();
    }
    setState({ status: "ready", progress: { total, downloaded: total } });
  } catch (error) {
    setState({ status: "error", error: String(error) });
    throw error;
  }
}

export async function restartApp(): Promise<void> {
  if (!isDesktopMode()) throw new Error("Restart is only available in desktop mode");
  const { invoke } = await import("@tauri-apps/api/core");
  // Rust-side command: stops the gateway (SIGKILL group + reap) before
  // restarting, so the new instance's gateway doesn't race the old one's
  // port. A bare plugin-process relaunch spawns the new app first and the
  // old gateway outlives the new one's port probe.
  await invoke("restart_app");
}

export function resetUpdater(force = false): void {
  if (
    !force &&
    (pendingCheck || ["downloading", "installing", "ready"].includes(state.status))
  )
    return;
  setState(initialState);
}
