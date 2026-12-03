"use client";

import React, { useState } from "react";
import { useAui, useAuiState } from "@assistant-ui/react";
import { Button } from "@/components/ui/Button";
import type { QuickReplyOffer } from "./quickReplies";

/**
 * The suggested replies under the transcript: one button each, plain text. A click sends that text as the person's
 * message through the thread runtime (the same path as the composer, for both chat protocols) and retires the offer.
 * Rendered inside the runtime provider.
 */
export function SuggestedReplyButtons({ offer, disabled }: { offer: QuickReplyOffer | null; disabled: boolean }) {
  const aui = useAui();
  const running = useAuiState((s) => s.thread.isRunning);
  const [used, setUsed] = useState<string | null>(null);
  if (!offer || running || used === offer.key) return null;
  return (
    <div role="group" aria-label="Suggested replies" data-testid="chat-quick-replies" className="mt-3 flex min-w-0 flex-wrap gap-2">
      {offer.replies.map((reply) => (
        <Button
          key={reply}
          type="button"
          variant="secondary"
          size="sm"
          disabled={disabled}
          className="h-auto min-h-8 max-w-full whitespace-normal break-words py-1 text-left"
          onClick={() => {
            setUsed(offer.key);
            aui.thread().append(reply);
          }}
        >
          {reply}
        </Button>
      ))}
    </div>
  );
}
