import React from "react";
import { formatShortDateTime } from "@/lib/format";

/**
 * A timestamp in a list: date and short time on one line, the full value in the title. `empty` is
 * shown when there is none; a value that does not parse is shown as it is.
 */
export function DateTime({ iso, empty = "Never" }: { iso: string | null | undefined; empty?: string }) {
  if (!iso) return <>{empty}</>;
  const t = Date.parse(iso);
  if (Number.isNaN(t)) return <>{iso}</>;
  return (
    <time dateTime={iso} title={new Date(t).toLocaleString()} className="whitespace-nowrap">
      {formatShortDateTime(iso)}
    </time>
  );
}
