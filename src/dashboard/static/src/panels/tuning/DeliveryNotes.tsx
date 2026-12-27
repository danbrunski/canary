import { cn } from "../../styles";
import type { DelaySensitivity, DeliveryEngine, DeliveryPairing } from "../../types/workbench";

const ENGINE_NAMES: Record<DeliveryEngine["induction"], string> = {
  naturally_aspirated: "Naturally aspirated engine",
  forced: "Boosted engine",
  undeclared: "Engine not declared",
  unresolved: "Engine not known",
};

/** Which engine each figure is from, what a boosted one can contain, and
 *  whether it holds across the delay bracket. Says nothing when every session
 *  is from one engine without boost. */
export function EngineNotes({ engines }: { engines: DeliveryEngine[] }) {
  const cautioned = (engine: DeliveryEngine) =>
    engine.induction === "forced" || engine.induction === "unresolved";
  if (engines.length < 2 && !engines.some(cautioned)) return null;
  return (
    <ul aria-label="Engines" className="m-0 mb-1 list-none space-y-1 p-0 text-xs text-fg-dim">
      {engines.map((engine) => (
        <li key={engine.sessions[0]}>
          <span className={cn(cautioned(engine) && "text-warn")}>
            {ENGINE_NAMES[engine.induction]}
          </span>
          {engine.hardware_configuration && (
            <>
              {" "}
              (<code>{engine.hardware_configuration}</code>)
            </>
          )}
          :{" "}
          {engine.band_averaged_pct === null
            ? "no samples"
            : `band-averaged ${engine.band_averaged_pct.toFixed(2)} % · n ${engine.n}`}{" "}
          · {engine.sessions.length} session(s)
          {cautioned(engine) && <> — {engine.limitations}</>}
          {engines.length > 1 && <DelayStability sensitivity={engine.delay_sensitivity} />}
        </li>
      ))}
    </ul>
  );
}

/** What "same instant" means for these numbers, stated rather than implied. */
export function PairingNote({ pairing }: { pairing: DeliveryPairing }) {
  const delay = pairing.transport_delay_s;
  const bracket = pairing.transport_delay_bracket_s;
  return (
    <p className="m-0 mb-1 text-xs text-fg-dim" role="note" aria-label="Pairing">
      Target <code>{pairing.target_spec}</code> paired with <code>{pairing.measured_spec}</code> by
      acquisition time within {(pairing.max_separation_s * 1000).toFixed(0)} ms
      {pairing.transport_delay_modelled && delay != null
        ? `, with the λ read nearest t + ${(delay * 1000).toFixed(0)} ms (transport delay${
            bracket ? `, ${bracket[0]}–${bracket[1]} s supported` : ""
          })`
        : "; transport delay is not modelled on this route"}
      ; only a target steady within {pairing.target_step_tolerance} λ for{" "}
      {pairing.steady_target_dwell_s} s and {pairing.post_fuel_cut_holdoff_s} s clear of fuel cut
      counts.
    </p>
  );
}

/** A delay-bracket result that does not hold is said, never smoothed over. */
export function DelayStability({ sensitivity }: { sensitivity: DelaySensitivity | null }) {
  if (!sensitivity || sensitivity.stable) return null;
  return (
    <p className="m-0 mb-1 text-xs text-accent-2" role="alert" aria-label="Delay sensitivity">
      Unstable across the transport-delay bracket: {sensitivity.reason} (
      {sensitivity.at
        .map(
          (row) =>
            `${row.delay_s} s: ${row.band_averaged_pct == null ? "none" : `${row.band_averaged_pct.toFixed(2)} %`}`,
        )
        .join(", ")}
      ).
    </p>
  );
}
