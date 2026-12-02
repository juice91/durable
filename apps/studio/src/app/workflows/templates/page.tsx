"use client";

import React from "react";
import { PageHeader } from "@/components/frame/PageHeader";
import { WorkflowTemplates } from "@/components/workflows/WorkflowTemplates";
import { navCrumb } from "@/lib/nav";

/** `/workflows/templates`: the Templates button on the workflow list. */
export default function WorkflowTemplatesPage() {
  return (
    <>
      <PageHeader crumbs={[navCrumb("workflows"), { label: "Templates" }]} documentTitle="Templates" />
      <div className="flex min-w-0 flex-col gap-4 p-4">
        <WorkflowTemplates />
      </div>
    </>
  );
}
