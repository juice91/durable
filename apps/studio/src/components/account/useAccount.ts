"use client";

import { useEffect, useState, useSyncExternalStore } from "react";
import { loadPicture } from "@/lib/auth/avatar";
import { getTokens, subscribeTokens } from "@/lib/auth/session";
import { loadCapabilities, type IamCapabilities } from "@/lib/iam";

/** The signed-in person (once known) with the capabilities answer that names them, their picture (ZITADEL only) and when
 *  the Studio session's token lapses (ZITADEL only). */
export function useAccount(): { me: IamCapabilities["me"] | null; caps: IamCapabilities | null; picture: string | null; expiresAt: number | null } {
  const [caps, setCaps] = useState<IamCapabilities | null>(null);
  const me = caps?.me ?? null;
  const [picture, setPicture] = useState<string | null>(null);
  useEffect(() => {
    let live = true;
    loadCapabilities()
      .then((answer) => live && setCaps(answer))
      .catch(() => undefined); // a failed read shows nothing; the next page load asks again
    return () => {
      live = false;
    };
  }, []);
  const zitadel = me?.provider === "zitadel";
  useEffect(() => {
    if (!zitadel) return;
    let live = true;
    void loadPicture().then((url) => live && setPicture(url));
    return () => {
      live = false;
    };
  }, [zitadel]);
  const tokens = useSyncExternalStore(subscribeTokens, getTokens, () => null);
  return { me, caps, picture: zitadel ? picture : null, expiresAt: zitadel && tokens ? tokens.expiresAt : null };
}
