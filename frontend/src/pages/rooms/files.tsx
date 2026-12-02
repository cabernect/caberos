import { useEffect, useMemo, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { Download, FileText, Loader2, Upload, X } from "lucide-react";
import { api, roomFileBackend, workspaceBackend, type PreviewSource } from "@/lib/api";
import type { ArtifactRevisionInfo, PreviewPayload, RoomFile, RoomInvocation } from "@/lib/types";
import { Button } from "@/components/ui/button";
import { PreviewPanel } from "@/components/previews/PreviewPanel";
import { formatBytes } from "@/components/previews/renderers";

export function RoomFilePreview({ roomId, file, onClose }: {
  roomId: string; file: RoomFile; onClose: () => void;
}) {
  const backend = useMemo(() => roomFileBackend(roomId, file.id), [roomId, file.id]);
  return <PreviewPanel agentId="" source={{ path: file.name }} backend={backend} onClose={onClose} className="h-full" />;
}

export function RoomFilesPanel({ roomId, active, selected, source, initialPreview, onToggle, onPublished, onClose }: {
  roomId: string;
  active: boolean;
  selected: RoomFile[];
  source: RoomInvocation | null;
  initialPreview?: RoomFile | null;
  onToggle: (file: RoomFile) => void;
  onPublished: () => void;
  onClose: () => void;
}) {
  const [files, setFiles] = useState<RoomFile[]>([]);
  const [preview, setPreview] = useState<RoomFile | null>(initialPreview ?? null);
  const [path, setPath] = useState("");
  const [inspected, setInspected] = useState<PreviewPayload | null>(null);
  const [revisions, setRevisions] = useState<ArtifactRevisionInfo[]>([]);
  const [revisionId, setRevisionId] = useState("");
  const [busy, setBusy] = useState(false);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const container = useRef<HTMLDivElement>(null);
  const input = useRef<HTMLInputElement>(null);
  const sourceBackend = useMemo(
    () => source ? workspaceBackend(source.agent_id, source.session_id ?? undefined) : null,
    [source],
  );
  useEffect(() => {
    let current = true;
    api.listRoomFiles(roomId).then((next) => {
      if (current) setFiles((existing) => {
        const known = new Set(next.map((file) => file.id));
        return [...next, ...existing.filter((file) => !known.has(file.id))];
      });
    })
      .catch((e) => { if (current) setError(String(e.message ?? e)); })
      .finally(() => { if (current) setLoading(false); });
    return () => { current = false; };
  }, [roomId]);
  useEffect(() => {
    const previous = document.activeElement as HTMLElement | null;
    container.current?.focus();
    return () => previous?.focus();
  }, []);

  const published = (file: RoomFile) => {
    setFiles((current) => [...current, file]);
    if (selected.length < 8 && selected.reduce((sum, item) => sum + item.byte_size, 0) + file.byte_size <= 40 * 1024 * 1024) onToggle(file);
    setInspected(null);
    setPath("");
    onPublished();
  };
  const upload = async (file: File) => {
    if (file.size > 20 * 1024 * 1024 || (file.type.startsWith("image/") && file.size > 15 * 1024 * 1024)) {
      setError("Files must be at most 20 MiB; images at most 15 MiB.");
      return;
    }
    setBusy(true);
    setError(null);
    try { published(await api.uploadRoomFile(roomId, file)); }
    catch (e) { setError(e instanceof Error ? e.message : "Upload failed"); }
    finally { setBusy(false); }
  };
  const inspect = async () => {
    if (!source) return;
    setBusy(true);
    setError(null);
    try {
      const result = await api.previewFile(source.agent_id, { path, sessionId: source.session_id ?? undefined });
      const history = result.artifact
        ? (await api.listArtifactRevisions(source.agent_id, result.artifact.id)).revisions
        : [];
      setRevisions(history);
      setRevisionId(result.artifact?.tracking_status === "tracked" ? result.artifact.current_revision_id ?? "" : "");
      setInspected(result);
      setPath(result.path || path);
    } catch (e) { setError(e instanceof Error ? e.message : "Cannot inspect output"); }
    finally { setBusy(false); }
  };
  const share = async () => {
    if (!source || !inspected) return;
    setBusy(true);
    setError(null);
    try {
      published(await api.shareRoomOutput(roomId, {
        invocation_id: source.id,
        ...(revisionId && inspected.artifact ? {
          artifact_id: inspected.artifact.id, revision_id: revisionId,
        } : { path, expected_sha256: inspected.source?.sha256 }),
      }));
    } catch (e) { setError(e instanceof Error ? e.message : "Cannot share output"); }
    finally { setBusy(false); }
  };
  const inspectionSource: PreviewSource = revisionId && inspected?.artifact
    ? { artifactId: inspected.artifact.id, revisionId }
    : { path };

  return <div className="fixed inset-0 z-50 flex justify-end bg-ink/20" onMouseDown={(e) => {
    if (e.target === e.currentTarget) onClose();
  }}>
    <div ref={container} role="dialog" aria-modal="true" aria-label="Room shared files" tabIndex={-1}
      className="flex h-full w-full max-w-2xl flex-col border-l border-line bg-surface shadow-xl outline-none"
      onKeyDown={(e) => {
        if (e.key === "Escape") {
          e.preventDefault(); e.stopPropagation();
          if (preview) setPreview(null); else if (inspected) setInspected(null); else onClose();
        }
        if (e.key === "Tab") {
          const elements = Array.from(container.current?.querySelectorAll<HTMLElement>('button:not(:disabled), input:not(:disabled), select:not(:disabled), a[href], [tabindex="0"]') ?? []);
          const index = elements.indexOf(document.activeElement as HTMLElement);
          if (index < 0 || (!e.shiftKey && index === elements.length - 1) || (e.shiftKey && index === 0)) {
            e.preventDefault(); (e.shiftKey ? elements.at(-1) : elements[0])?.focus();
          }
        }
      }}>
      <header className="flex items-center justify-between border-b border-line px-5 py-4">
        <div><h2 className="text-[15px] font-semibold text-ink">Shared files</h2>
          <p className="mt-1 text-[12px] text-ink-muted">Frozen copies. No shared workspace.</p></div>
        <Button variant="ghost" size="icon-sm" aria-label="Close shared files" onClick={onClose}><X /></Button>
      </header>
      {error && <p role="alert" className="mx-5 mt-4 rounded-md bg-danger-tint p-3 text-[13px] text-danger">{error}</p>}
      {preview ? <div className="min-h-0 flex-1"><RoomFilePreview roomId={roomId} file={preview} onClose={() => setPreview(null)} /></div> : (
        <div className="min-h-0 flex-1 overflow-y-auto p-5">
          <p className="mb-4 rounded-md bg-sunken p-3 text-[12px] leading-5 text-ink-muted">
            Sharing makes a copy available to current and later room members. Select files for the next message;
            only addressed agents receive staged copies. Uploading or sharing does not start a run.
          </p>
          {active && <div className="mb-5">
            <input ref={input} type="file" className="sr-only" tabIndex={-1} aria-label="Upload room input" disabled={busy}
              onChange={(e) => { const file = e.target.files?.[0]; e.target.value = ""; if (file) void upload(file); }} />
            <Button variant="outline" disabled={busy} onClick={() => input.current?.click()}>
              {busy ? <Loader2 className="animate-spin" /> : <Upload />} Upload room input
            </Button>
            <p className="mt-2 text-[11px] text-ink-faint">20 MiB per file · Images up to 15 MiB · Frozen copies remain available after archive</p>
          </div>}
          {active && source && <section className="mb-6 rounded-lg border border-line p-4">
            <h3 className="mb-3 text-[13px] font-medium text-ink">Share output from {source.agent_name}</h3>
            <label className="block text-[12px] text-ink-muted">Workspace-relative output path
              <input value={path} disabled={Boolean(inspected) || busy} onChange={(e) => setPath(e.target.value)}
                placeholder="artifacts/report.pdf" className="mt-2 w-full rounded-md border border-line bg-surface px-3 py-2 font-mono text-[12px] text-ink" />
            </label>
            {inspected ? <>
              {inspected.artifact && revisions.length > 0 && <label className="mt-3 block text-[12px] text-ink-muted">Version to share
                <select aria-label="Version to share" value={revisionId} onChange={(e) => setRevisionId(e.target.value)}
                  className="mt-2 w-full rounded-md border border-line bg-surface p-2 text-ink">
                  <option value="">Selected live bytes (ordinary snapshot)</option>
                  {revisions.map((revision) => <option key={revision.revision_id} value={revision.revision_id}>
                    Revision {revision.revision_number}{revision.current ? " (current)" : ""} · {formatBytes(revision.byte_size)}
                  </option>)}
                </select>
              </label>}
              <div className="mt-3 h-72 overflow-hidden rounded-md border border-line">
                <PreviewPanel agentId="" source={inspectionSource} backend={sourceBackend!} />
              </div>
              <p className="mt-2 text-[11px] leading-5 text-ink-muted">Only this file/version is copied. Sibling files stay private. Changes since inspection are rejected.</p>
              <div className="mt-3 flex gap-2">
                <Button disabled={busy} onClick={() => void share()}>Share frozen copy</Button>
                <Button variant="ghost" disabled={busy} onClick={() => setInspected(null)}>Change file</Button>
              </div>
            </> : <Button className="mt-3" variant="outline" disabled={!path.trim() || busy} onClick={() => void inspect()}>Inspect selected output</Button>}
          </section>}
          {loading ? <p className="text-[13px] text-ink-muted">Loading shared files…</p> : !files.length
            ? <p className="py-8 text-center text-[13px] text-ink-muted">No files shared. Private workspace files are never published automatically.</p>
            : <ul className="divide-y divide-line">{files.map((file) => {
              const checked = selected.some((item) => item.id === file.id);
              const overLimit = !checked && (selected.length >= 8 || selected.reduce((sum, item) => sum + item.byte_size, 0) + file.byte_size > 40 * 1024 * 1024);
              return <li key={file.id} className="py-4">
                <div className="flex items-start gap-3">
                  {active && <input type="checkbox" className="mt-1 accent-accent" checked={checked} disabled={!file.available || overLimit}
                    aria-label={`Use ${file.name} in next message`} onChange={() => onToggle(file)} />}
                  <FileText className="mt-0.5 h-4 w-4 shrink-0 text-ink-muted" />
                  <div className="min-w-0 flex-1">
                    <button className="max-w-full truncate text-left text-[13px] font-medium text-ink hover:underline" onClick={() => setPreview(file)} aria-label={`Preview ${file.name}`}>{file.name}</button>
                    <p className="mt-1 text-[11px] text-ink-muted">{formatBytes(file.byte_size)} · {file.source_kind === "artifact_revision" ? "Artifact revision" : "Ordinary attachment"}{file.source_agent_name ? ` · ${file.source_agent_name}` : " · Uploaded"}</p>
                    <p className="mt-1 truncate font-mono text-[10px] text-ink-faint" title={file.sha256}>SHA-256 {file.sha256}</p>
                    {file.revision_id && <p className="mt-1 font-mono text-[10px] text-ink-faint" title={file.revision_id}>Revision {file.revision_id.slice(0, 8)}</p>}
                    {file.source_agent_id && file.source_run_id && <Link className="mt-1 inline-block text-[11px] text-ink-muted hover:text-accent"
                      to={`/traces/${file.source_agent_id}/${file.source_run_id}`}>Source run</Link>}
                    {!file.available && <p className="mt-1 text-[12px] text-danger">Retained bytes unavailable. The live source will not be substituted.</p>}
                  </div>
                  <Button variant="ghost" size="icon-sm" aria-label={`Download ${file.name}`} disabled={!file.available}
                    onClick={() => { void api.downloadRoomFile(roomId, file).catch((e) => setError(String(e.message ?? e))); }}><Download /></Button>
                </div>
              </li>;
            })}</ul>}
        </div>
      )}
    </div>
  </div>;
}
