import type { HTMLAttributes } from "react";
import { cn } from "@/lib/utils";

export interface CleaAvatarImgProps extends HTMLAttributes<HTMLDivElement> {
  /** `"face"` zooms onto Clea's face & sunset halo (default); `"full"` renders the full SVG frame. */
  framing?: "face" | "full";
}

/**
 * Lightweight 1-node `<img>` renderer for `/clea-avatar.svg`.
 * Avoids importing or parsing the 1.3 MB raw SVG string in repeated chat messages, docks, and dialogs
 * while preserving native SVG CSS animations in Chromium/Electron.
 */
export function CleaAvatarImg({ className, framing = "face", ...props }: CleaAvatarImgProps) {
  return (
    <div
      data-avatar-src="/clea-avatar.svg"
      aria-hidden="true"
      className={cn(
        "inline-flex shrink-0 items-center justify-center rounded-full overflow-hidden",
        className,
      )}
      {...props}
    >
      <img
        src="/clea-avatar.svg"
        alt=""
        draggable={false}
        className={cn(
          "block h-full w-full object-cover select-none",
          framing === "face" && "scale-[1.62] translate-y-[18%]",
        )}
      />
    </div>
  );
}
