import { TriangleAlert } from "lucide-react";
import type { Schema } from "../api/client";
import type { GlossaryKey } from "../utils/glossary";
import GlossaryTerm from "./GlossaryTerm";

const roleTerm: Record<Schema["Role"], GlossaryKey> = {
  is_locked_conservative: "DEF50", is_locked_flagship: "E4M", is_locked_volcap: "V5",
  exploratory_observer_only: "C3", benchmark_ew_prop: "PIT300_ex688_EW_PROP", benchmark_index: "CSI300_Index",
};

export default function RiskBadge({role, label}: {role: Schema["Role"]; label: string}) {
  const observer = label.includes("OBSERVATION") || role === "exploratory_observer_only";
  const kind = observer ? "observer" : role.startsWith("benchmark") ? "benchmark"
    : role === "is_locked_volcap" ? "volcap" : "candidate";
  return <span className={`badge risk-${kind}`}>
    {observer && <TriangleAlert size={13} aria-hidden="true" />}<GlossaryTerm term={roleTerm[role]} />
  </span>;
}
