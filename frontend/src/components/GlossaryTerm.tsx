import { useId, useState, type ReactNode } from "react";
import { glossary, type GlossaryKey } from "../utils/glossary";

export default function GlossaryTerm({term, children}: {term: GlossaryKey; children?: ReactNode}) {
  const id = useId();
  const [pinned, setPinned] = useState(false);
  const [dismissed, setDismissed] = useState(false);
  const [label, explanation] = glossary[term];
  return <span className="glossary-term" data-pinned={pinned} data-dismissed={dismissed}
    onMouseLeave={() => setDismissed(false)}>
    <button type="button" className="glossary-trigger" aria-describedby={id}
      onFocus={() => setDismissed(false)}
      onBlur={() => setPinned(false)}
      onClick={() => {setDismissed(pinned); setPinned(!pinned);}}
      onKeyDown={(event) => {
        if (event.key === "Escape") {setPinned(false); setDismissed(true);}
      }}>{children ?? label}</button>
    <span id={id} className="glossary-tooltip" role="tooltip">{explanation}</span>
  </span>;
}
