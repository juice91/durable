"use client";

import React, { useEffect, useState } from "react";
import { ImageOff } from "lucide-react";
import { fetchKnowledgeImage } from "@/lib/knowledge";
import { ICON_STROKE_WIDTH } from "@/lib/icons";
import { focusRing } from "@/components/ui/Button";
import { cn } from "@/lib/cn";

/**
 * A knowledge base image as a thumbnail that opens full size. The route needs the bearer, so the
 * bytes are fetched and shown as a blob URL.
 */
export function KbImage({ path, alt }: { path: string; alt: string }) {
  const [url, setUrl] = useState<string | null>(null);
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    let objectUrl: string | null = null;
    const controller = new AbortController();
    setUrl(null);
    setFailed(false);
    fetchKnowledgeImage(path, controller.signal).then(
      (blob) => {
        if (controller.signal.aborted) return;
        objectUrl = URL.createObjectURL(blob);
        setUrl(objectUrl);
      },
      () => {
        if (!controller.signal.aborted) setFailed(true);
      },
    );
    return () => {
      controller.abort();
      if (objectUrl) URL.revokeObjectURL(objectUrl);
    };
  }, [path]);

  if (failed) {
    return (
      <p className="flex items-center gap-1.5 text-caption text-muted-foreground" data-testid="knowledge-image-unavailable">
        <ImageOff aria-hidden="true" strokeWidth={ICON_STROKE_WIDTH} className="size-4 shrink-0" />
        The image could not be loaded.
      </p>
    );
  }
  if (!url) return <div role="status" aria-label="Loading image" className="h-40 w-40 rounded-md border border-border bg-fill-hover" />;
  return (
    <a href={url} target="_blank" rel="noopener noreferrer" className={cn("inline-block max-w-full rounded-md", focusRing)} data-testid="knowledge-image-link">
      {/* eslint-disable-next-line @next/next/no-img-element */}
      <img src={url} alt={alt} data-testid="knowledge-image" className="max-h-60 max-w-full rounded-md border border-border bg-surface object-contain" />
    </a>
  );
}
