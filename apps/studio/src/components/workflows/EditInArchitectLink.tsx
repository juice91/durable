"use client";

import React, { useEffect, useState } from "react";
import Link from "next/link";
import { buttonVariants } from "@/components/ui/Button";
import { readWorkflowForm } from "@/lib/architect-workflow";
import { useCan } from "@/lib/permissions";
import { routes } from "@/lib/routes";

/**
 * "Edit in Architect" on a workflow's page: offered when the Architect page's form can open the workflow's draft
 * (the Architect has an id for it, the form can write what it says, and it is not archived) and the caller may edit it.
 */
export function EditInArchitectLink({ workflowId, revision }: { workflowId: string; revision?: number }) {
  const mayEdit = useCan("workflow", workflowId, "edit");
  const [editable, setEditable] = useState<string | null>(null);
  useEffect(() => {
    let cancelled = false;
    readWorkflowForm(workflowId).then(
      (found) => {
        if (!cancelled) setEditable(found.spec && !found.archived ? workflowId : null);
      },
      () => {
        if (!cancelled) setEditable(null);
      },
    );
    return () => {
      cancelled = true;
    };
  }, [workflowId, revision]);
  if (!mayEdit || editable !== workflowId) return null;
  return (
    <Link href={routes.architectWorkflow(workflowId)} className={buttonVariants({ variant: "secondary", size: "sm" })}>
      Edit in Architect
    </Link>
  );
}
