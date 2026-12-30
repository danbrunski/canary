import type { EepromCheck, EepromRecord } from "../../types/eeprom";
import { Chip } from "./romLibraryParts";

/** How sure the meaning of a record is; shown wherever its value is. */
export function SureChip({ confidence }: { confidence: EepromRecord["confidence"] }) {
  if (confidence === "confirmed") return <Chip tone="ok">Confirmed</Chip>;
  if (confidence === "inferred") return <Chip tone="warn">Inferred</Chip>;
  return <Chip tone="faint">Not identified</Chip>;
}

export function ChecksSummaryChip({ checks }: { checks: EepromCheck[] }) {
  if (checks.some((check) => check.status === "fail"))
    return <Chip tone="bad">a check failed</Chip>;
  if (checks.length > 0 && checks.every((check) => check.status === "pass"))
    return <Chip tone="ok">checks passed</Chip>;
  return <Chip tone="faint">not fully checked</Chip>;
}
