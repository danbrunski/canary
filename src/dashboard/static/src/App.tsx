import { Suspense } from "react";

import { PageLoading } from "./components/PageLoading";
import { PairingApprovalPrompt } from "./components/PairingApprovalPrompt";
import { RamTableNotice } from "./components/RamTableNotice";
import { PairingCard } from "./components/PairingCard";
import { PanelErrorBoundary } from "./components/PanelErrorBoundary";
import { PhoneNav } from "./components/PhoneNav";
import { useAnomalyStream } from "./hooks/useAnomalyStream";
import { useBehaviorLive } from "./hooks/useBehaviorLive";
import { useBehaviorModels } from "./hooks/useBehaviorModels";
import { useCompanionSettings } from "./hooks/useCompanionSettings";
import { useBindings } from "./hooks/useBindings";
import { useConnectivity } from "./hooks/useConnectivityMode";
import { useControlToken } from "./hooks/useControlToken";
import { useHashRoute } from "./hooks/useHashRoute";
import { useIsPhone } from "./hooks/useMediaQuery";
import { useScoreStream } from "./hooks/useScoreStream";
import { useStatus } from "./hooks/useStatus";
import { useTelemetryStream } from "./hooks/useTelemetryStream";
import { useTheme } from "./hooks/useTheme";
import { DashboardShell } from "./panels/DashboardShell";
import { DriveScreen } from "./panels/DriveScreen";
import type { DashboardData } from "./panels/Workbench";
import { lazyChunk } from "./lib/lazyChunk";
import type { WorkbenchItem } from "./types";

// The Drive screen is the in-vehicle landing page and must come up on a phone
// over the Pi's Wi-Fi without the other forty pages: the whole Workbench is its
// own chunk, fetched when the operator first leaves Drive (R28.6). The build
// fails if the entry chunk outgrows its budget (`vite.config.ts`).
const loadWorkbench = () => import("./panels/Workbench");
const Workbench = lazyChunk(loadWorkbench, "Workbench");

// Once Drive is up and the browser is idle, fetch the Workbench chunk and then
// the Engine Tuning chunks so the service worker has them cached: the
// dashboard has to keep opening its pages when the Pi is rebooting mid-drive,
// and a chunk nobody opened would not be (operator, 2026-11-15).
if (import.meta.env.PROD && typeof window !== "undefined") {
  const prefetch = () =>
    void loadWorkbench()
      .then((workbench) => workbench.prefetchTuningPages())
      .catch(() => undefined);
  window.addEventListener("load", () => {
    if ("requestIdleCallback" in window) window.requestIdleCallback(prefetch, { timeout: 10_000 });
    else setTimeout(prefetch, 3_000);
  });
}

/** Top-level app: owns the Drive↔Workbench context and the active Workbench
 *  view (mirrored to the URL hash for kiosk reload), wires hooks into the
 *  shell. The mode drives the whole layout (see DashboardShell); the
 *  Workbench owns its grouped navigation. */
export default function App() {
  const { mode, item, setMode, setItem } = useHashRoute();
  const theme = useTheme();
  const telemetry = useTelemetryStream();
  const anomalies = useAnomalyStream();
  const liveScores = useScoreStream();
  const { status, error: statusError } = useStatus();
  const { mode: connectivity, linkedPi } = useConnectivity(status !== null && statusError === null);
  const behaviorModels = useBehaviorModels();
  const behaviorLive = useBehaviorLive();
  const bindings = useBindings();
  const controlToken = useControlToken();
  const companion = useCompanionSettings();
  const phone = useIsPhone();
  // A Workbench page opened from the phone bottom bar or More sheet leaves
  // the driving context, as the desktop mode toggle does.
  const openItem = (next: WorkbenchItem) => {
    setItem(next);
    setMode("parked");
  };

  const data: DashboardData = {
    mode,
    channels: telemetry.channels,
    bindings,
    events: anomalies.events,
    liveScores: liveScores.scores,
    status,
    statusError,
    behaviorModels: behaviorModels.data,
    behaviorModelsError: behaviorModels.error,
    behaviorLive,
    token: controlToken.token,
    companion,
  };

  return (
    <DashboardShell
      appMode={mode}
      onToggleMode={() => setMode(mode === "driving" ? "parked" : "driving")}
      theme={theme.theme}
      onToggleTheme={theme.toggle}
      telemetryState={telemetry.connection}
      anomalyState={anomalies.connection}
      controlState={controlToken.hasToken ? "open" : "closed"}
      controlReady={controlToken.hasToken}
      connectivity={connectivity}
      linkedPi={linkedPi}
      events={anomalies.events}
      liveMode={behaviorLive?.operating_mode ?? null}
      status={status}
      channels={telemetry.channels}
      token={controlToken.token}
      onTokenChange={controlToken.setToken}
      phone={phone}
      bottomNav={
        <PhoneNav
          mode={mode}
          item={item}
          onDrive={() => setMode("driving")}
          onNavigate={openItem}
        />
      }
    >
      {!controlToken.hasToken && connectivity === "live-pi" && (
        <PairingCard onPaired={controlToken.setToken} />
      )}
      {controlToken.hasToken && <PairingApprovalPrompt token={controlToken.token} />}
      {controlToken.hasToken && <RamTableNotice token={controlToken.token} />}
      {mode === "driving" ? (
        <PanelErrorBoundary resetKey="drive">
          <DriveScreen
            channels={telemetry.channels}
            bindings={bindings}
            scheduler={status?.health?.obd_scheduler}
          />
        </PanelErrorBoundary>
      ) : (
        <PanelErrorBoundary resetKey="workbench">
          <Suspense fallback={<PageLoading />}>
            <Workbench active={item} onNavigate={setItem} data={data} phone={phone} />
          </Suspense>
        </PanelErrorBoundary>
      )}
    </DashboardShell>
  );
}
