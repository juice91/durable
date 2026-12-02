"use client";

import Link from "next/link";
import React, { useEffect, useState } from "react";
import { Badge } from "@/components/ui/Badge";
import { routes } from "@/lib/routes";
import { secretsUsed, type UsedSecret } from "@/lib/secrets";

function places(secret: UsedSecret): string {
  return [secret.draft ? "draft" : null, secret.published ? `v${secret.latest_version}` : null].filter(Boolean).join(", ");
}

/**
 * "Secrets used" on an agent or a workflow page: the secrets its draft and latest published version name, and those the
 * workflows it runs name (docs/secrets.md). Names only. Nothing is shown when there are none or they cannot be read.
 */
export function SecretsUsed({ kind, id, wrapper }: { kind: "agent" | "workflow"; id: string; wrapper?: (content: React.ReactNode) => React.ReactNode }) {
  const [secrets, setSecrets] = useState<UsedSecret[]>([]);

  useEffect(() => {
    const controller = new AbortController();
    setSecrets([]);
    secretsUsed(kind, id, controller.signal).then(
      (found) => {
        if (!controller.signal.aborted) setSecrets(Array.isArray(found?.secrets) ? found.secrets : []);
      },
      () => undefined,
    );
    return () => controller.abort();
  }, [kind, id]);

  if (secrets.length === 0) return null;
  const section = (
    <section aria-label="Secrets used" data-testid="secrets-used" className="min-w-0">
      {wrapper ? null : <h2 className="mb-1.5 text-label font-semibold text-foreground">Secrets used</h2>}
      <ul className="space-y-1.5">
        {secrets.map((secret) => (
          <li key={secret.name} data-secret={secret.name} className="min-w-0 text-caption text-muted-foreground">
            <Link href={routes.settingsTab("secrets")} className="break-all font-mono text-foreground underline underline-offset-4 hover:no-underline">
              {secret.name}
            </Link>{" "}
            {secret.exists === false ? <Badge variant="warning">not stored</Badge> : null} {places(secret)}
            {secret.via.map((child) => (
              <span key={`${child.workflow_id}:${child.version}`} className="block">
                through{" "}
                <Link href={routes.workflow(child.workflow_id)} className="text-foreground underline underline-offset-4 hover:no-underline">
                  {child.name}
                </Link>{" "}
                v{child.version}
              </span>
            ))}
          </li>
        ))}
      </ul>
    </section>
  );
  return <>{wrapper ? wrapper(section) : section}</>;
}
