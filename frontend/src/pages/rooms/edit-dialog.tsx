import { useEffect, useRef, useState, type FormEvent } from "react";
import { Dialog } from "@base-ui/react/dialog";
import { Camera, MessagesSquare, X } from "lucide-react";
import { api } from "@/lib/api";
import type { Room } from "@/lib/types";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import { RoomAvatar } from "./avatar";

export function RoomEditDialog({
  room,
  onUpdated,
  onClose,
}: {
  room: Room;
  onUpdated: (room: Room) => void;
  onClose: () => void;
}) {
  const [name, setName] = useState(room.name);
  const [description, setDescription] = useState(room.description ?? "");
  const [file, setFile] = useState<File | null>(null);
  const [removeAvatar, setRemoveAvatar] = useState(false);
  const [preview, setPreview] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const fileInput = useRef<HTMLInputElement>(null);

  useEffect(() => {
    if (!file) {
      setPreview(null);
      return;
    }
    const url = URL.createObjectURL(file);
    setPreview(url);
    return () => URL.revokeObjectURL(url);
  }, [file]);

  const dirty = name.trim() !== room.name ||
    description.trim() !== (room.description ?? "") || file !== null ||
    (removeAvatar && room.has_avatar);
  const editable = room.status === "active";

  const save = async (event: FormEvent) => {
    event.preventDefault();
    if (busy || !editable || !name.trim() || !dirty) return;
    setBusy(true);
    setError(null);
    let detailsSaved = false;
    try {
      if (name.trim() !== room.name || description.trim() !== (room.description ?? "")) {
        onUpdated(await api.updateRoom(room.id, {
          name: name.trim(), description: description.trim(),
        }));
        detailsSaved = true;
      }
      if (file) onUpdated(await api.uploadRoomAvatar(room.id, file));
      else if (removeAvatar && room.has_avatar) onUpdated(await api.deleteRoomAvatar(room.id));
      onClose();
    } catch (cause) {
      const message = cause instanceof Error ? cause.message : "Couldn't save room";
      setError(detailsSaved ? `Room details saved, but the avatar wasn't updated. ${message}` : message);
    } finally {
      setBusy(false);
    }
  };

  return (
    <Dialog.Root open onOpenChange={(open) => { if (!open && !busy) onClose(); }}>
      <Dialog.Portal>
        <Dialog.Backdrop className="fixed inset-0 z-40 bg-black/35" />
        <Dialog.Popup className="fixed left-1/2 top-1/2 z-50 max-h-[calc(100dvh-2rem)] w-[calc(100%-2rem)] max-w-md -translate-x-1/2 -translate-y-1/2 overflow-y-auto rounded-xl border border-line bg-surface p-5 shadow-xl sm:p-6">
          <div className="flex items-start justify-between gap-3">
            <div>
              <Dialog.Title className="text-lg font-semibold text-ink">Edit room</Dialog.Title>
              <Dialog.Description className="mt-1 text-[13px] text-ink-muted">
                Update its name, description or avatar.
              </Dialog.Description>
            </div>
            <Dialog.Close render={<Button variant="ghost" size="icon-sm" />} aria-label="Close room editor" disabled={busy}>
              <X />
            </Dialog.Close>
          </div>
          <form onSubmit={(event) => void save(event)}>
            <fieldset disabled={busy || !editable} className="mt-6 space-y-5">
              <div className="flex items-center gap-4">
                {preview ? (
                  <img src={preview} alt="New room avatar preview" className="h-16 w-16 shrink-0 rounded-lg border border-line object-cover" />
                ) : (
                  <RoomAvatar roomId={room.id} hasAvatar={!removeAvatar && room.has_avatar} version={room.updated_at}
                    className="h-16 w-16 rounded-lg" fallback={<MessagesSquare className="h-6 w-6" />} />
                )}
                <div>
                  <div className="flex flex-wrap gap-2">
                    <Button type="button" variant="outline" size="sm" onClick={() => fileInput.current?.click()}>
                      <Camera /> Change avatar
                    </Button>
                    {(file || (room.has_avatar && !removeAvatar)) && (
                      <Button type="button" variant="ghost" size="sm" onClick={() => {
                        setFile(null); setRemoveAvatar(!!room.has_avatar);
                      }}>Remove</Button>
                    )}
                  </div>
                  <p className="mt-2 text-[11px] text-ink-faint">PNG, JPEG, WebP or GIF. Up to 5 MiB.</p>
                </div>
                <input ref={fileInput} aria-label="Room avatar file" type="file" className="hidden"
                  accept="image/png,image/jpeg,image/webp,image/gif" onChange={(event) => {
                    const selected = event.target.files?.[0];
                    event.target.value = "";
                    if (!selected) return;
                    if (selected.size > 5 * 1024 * 1024) {
                      setError("Avatar exceeds 5 MiB");
                      return;
                    }
                    setError(null); setFile(selected); setRemoveAvatar(false);
                  }} />
              </div>
              <div className="space-y-2">
                <label htmlFor="edit-room-name" className="text-[13px] font-medium text-ink">Room name</label>
                <Input id="edit-room-name" required maxLength={255} value={name} onChange={(event) => setName(event.target.value)} />
              </div>
              <div className="space-y-2">
                <label htmlFor="edit-room-description" className="text-[13px] font-medium text-ink">Description</label>
                <Textarea id="edit-room-description" rows={4} maxLength={2000} value={description}
                  placeholder="What is this room for?" onChange={(event) => setDescription(event.target.value)} />
                <p className="text-right text-[11px] text-ink-faint">{description.length}/2000</p>
              </div>
            </fieldset>
            {error && <p role="alert" className="mt-4 rounded-lg bg-danger-tint p-3 text-[13px] text-danger">{error}</p>}
            <div className="mt-6 flex justify-end gap-2 border-t border-line pt-4">
              <Button type="button" variant="ghost" disabled={busy} onClick={onClose}>Cancel</Button>
              <Button type="submit" disabled={busy || !editable || !dirty || !name.trim()}>
                {busy ? "Saving..." : "Save changes"}
              </Button>
            </div>
          </form>
        </Dialog.Popup>
      </Dialog.Portal>
    </Dialog.Root>
  );
}
