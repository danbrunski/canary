import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import type { RamTableNews } from "../types";
import { RamTableNotice } from "./RamTableNotice";

const NOT_LOADED = "Your RAM tables are not loaded";

function said(result: string, message: string, age_seconds = 0.4, at = "t1") {
  return { at, result, message, age_seconds };
}

function state(
  status: RamTableNews["status"],
  news: RamTableNews["news"] = null,
  detail = "",
): RamTableNews {
  return { status, detail, news };
}

describe("RamTableNotice", () => {
  it("says nothing where nothing watches the ECM", () => {
    const { container } = render(<RamTableNotice state={null} />);
    expect(container).toBeEmptyDOMElement();
  });

  it.each<RamTableNews["status"]>(["nothing_approved", "loaded", "ecm_off", "waiting"])(
    "says nothing without news when the status is %s",
    (status) => {
      const { container } = render(<RamTableNotice state={state(status)} />);
      expect(container).toBeEmptyDOMElement();
    },
  );

  it("says that the tables are loaded again, for ten seconds", () => {
    const message = "Your RAM tables are loaded again.";
    const { rerender } = render(
      <RamTableNotice state={state("loaded", said("applied", message))} />,
    );
    expect(screen.getByText(message)).toBeInTheDocument();
    rerender(<RamTableNotice state={state("loaded", said("applied", message, 10.5))} />);
    expect(screen.queryByText(message)).toBeNull();
  });

  it("keeps a miss until dismissed, however old, and shows the next one", () => {
    const old = said("not_reloaded", "…", 900);
    const { rerender } = render(
      <RamTableNotice state={state("not_reloaded", old, "the vehicle moved")} />,
    );
    expect(screen.getByText(NOT_LOADED)).toBeInTheDocument();
    expect(screen.getByText(/the vehicle moved/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Dismiss" }));
    expect(screen.queryByText(NOT_LOADED)).toBeNull();
    rerender(<RamTableNotice state={state("not_reloaded", { ...old, at: "t2" })} />);
    expect(screen.getByText(NOT_LOADED)).toBeInTheDocument();
  });

  it("does not repeat a miss as news once the operator has loaded them", () => {
    const { container } = render(
      <RamTableNotice state={state("loaded", said("not_reloaded", "not loaded again"))} />,
    );
    expect(container).toBeEmptyDOMElement();
  });
});
