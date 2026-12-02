"use client";

import React from "react";
import { PageHeader } from "@/components/frame/PageHeader";
import { WorkflowImport } from "@/components/workflows/WorkflowImport";
import { navCrumb } from "@/lib/nav";

/** `/workflows/import`: the Import button on the workflow list. */
export default function WorkflowImportPage() {
  return (
    <>
      <PageHeader crumbs={[navCrumb("workflows"), { label: "Import" }]} documentTitle="Import" />
      <div className="flex min-w-0 flex-col gap-4 p-4">
        <WorkflowImport />
      </div>
    </>
  );
}
