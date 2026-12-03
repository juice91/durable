"use client";

import React, { Suspense } from "react";
import { ArchitectPage } from "@/components/architect/ArchitectPage";

export default function ArchitectRoute() {
  return (
    <Suspense>
      <ArchitectPage />
    </Suspense>
  );
}
