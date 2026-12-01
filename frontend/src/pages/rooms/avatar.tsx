import { useEffect, useState, type ReactNode } from "react";
import { api } from "@/lib/api";
import { cn } from "@/lib/utils";

interface RoomAvatarProps {
  roomId: string;
  hasAvatar?: boolean;
  /** Re-fetch trigger — pass room.updated_at so a new upload refreshes. */
  version?: string;
  fallback: ReactNode;
  className?: string;
}

export function RoomAvatar({
  roomId,
  hasAvatar,
  version,
  fallback,
  className,
}: RoomAvatarProps) {
  const [url, setUrl] = useState<string | null>(null);

  useEffect(() => {
    if (!hasAvatar) {
      setUrl(null);
      return;
    }
    let cancelled = false;
    let objectUrl: string | null = null;
    api
      .fetchRoomAvatar(roomId, version)
      .then((u) => {
        if (cancelled) URL.revokeObjectURL(u);
        else {
          objectUrl = u;
          setUrl(u);
        }
      })
      .catch(() => setUrl(null));
    return () => {
      cancelled = true;
      if (objectUrl) URL.revokeObjectURL(objectUrl);
    };
  }, [roomId, hasAvatar, version]);

  return (
    <span
      className={cn(
        "flex shrink-0 items-center justify-center overflow-hidden rounded-md border border-line bg-surface text-ink-muted",
        className,
      )}
    >
      {url ? (
        <img src={url} alt="" className="h-full w-full object-cover" />
      ) : (
        fallback
      )}
    </span>
  );
}
