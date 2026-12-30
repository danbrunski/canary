import { useCallback } from "react";

import { getRomTables } from "../api/workbench";
import type { RomTableValues } from "../types/romLibrary";
import { useControlResource } from "./useControlResource";

const NONE: RomTableValues[] = [];

/** A stored image's tables, for naming its cells; none until they have loaded. */
export function useRomTables(token: string, sha: string | null): RomTableValues[] {
  const { data } = useControlResource(
    useCallback((signal: AbortSignal) => getRomTables(token, sha ?? "", signal), [token, sha]),
    { enabled: Boolean(token) && sha !== null, intervalMs: null },
  );
  return data?.tables ?? NONE;
}
