import { useCallback, useState } from "react";

import { getEcuFlash } from "../api/ecuFlash";
import { getRamTables } from "../api/ramTables";
import { ramRefusal } from "../lib/ramTables";
import { combineOutcomes } from "./followUpRead";
import { useAsyncAction } from "./useAsyncAction";
import { useControlResource } from "./useControlResource";

/** Trying a tune takes half a second and a flash about a minute, so while one runs its
 *  progress is looked for often. */
const TRYING_POLL_MS = 500;
const FLASHING_POLL_MS = 1000;
const IDLE_POLL_MS = 3000;

/** What the ECM runs, its flashed tune and any temporary one, and the flash that would
 *  keep it (W13). One conversation with the ECM at a time: `idle` is when one may start. */
export function useEcmTune(token: string) {
  const enabled = Boolean(token);
  const [trying, setTrying] = useState(false);
  const [flashing, setFlashing] = useState(false);
  /** Whether a flash ran while this was on screen: its result is news, an old one's is not. */
  const [flashSeen, setFlashSeen] = useState(false);

  const ram = useControlResource(
    useCallback((signal: AbortSignal) => getRamTables(token, signal), [token]),
    { enabled, intervalMs: trying ? TRYING_POLL_MS : IDLE_POLL_MS, describe: ramRefusal },
  );
  const flash = useControlResource(
    useCallback((signal: AbortSignal) => getEcuFlash(token, signal), [token]),
    { enabled, intervalMs: flashing ? FLASHING_POLL_MS : IDLE_POLL_MS },
  );
  const running = ram.data?.running ?? null;
  if ((running !== null) !== trying) setTrying(running !== null);
  const writing = flash.data?.status === "running";
  if (writing !== flashing) setFlashing(writing);
  if (writing && !flashSeen) setFlashSeen(true);

  const refreshRam = ram.refresh;
  const refreshFlash = flash.refresh;
  const refresh = useCallback(
    async () => combineOutcomes(...(await Promise.all([refreshRam(), refreshFlash()]))),
    [refreshRam, refreshFlash],
  );

  return {
    state: ram.data,
    flash: flash.data,
    flashSeen,
    error: ram.error ?? flash.error,
    running,
    idle: enabled && running === null && !writing && !flash.data?.repair_owed,
    refresh,
  };
}

export type EcmTuneState = ReturnType<typeof useEcmTune>;

/** Something one panel asks of the ECM or the library, and what it was refused for: each
 *  panel has its own, so a refusal shows where the button was. */
export function useAsk({ idle, refresh }: EcmTuneState) {
  const { notice, busy, run } = useAsyncAction();
  const ask = useCallback(
    (label: string, send: () => Promise<unknown>) =>
      run(
        label,
        async () => {
          try {
            await send();
          } catch (err) {
            throw new Error(ramRefusal(err), { cause: err });
          }
        },
        { okText: null, then: refresh },
      ),
    [run, refresh],
  );
  return { notice, ask, busy: busy !== null, idle: idle && busy === null };
}

export type Asking = ReturnType<typeof useAsk>;
