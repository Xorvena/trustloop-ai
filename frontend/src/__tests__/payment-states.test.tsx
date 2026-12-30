import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const toast = vi.fn();
let capture: () => Promise<unknown>;
let detail: Record<string, unknown>;
const calls: string[] = [];
vi.mock("@/components/shared/ui", async (orig) => ({ ...(await orig<typeof import("@/components/shared/ui")>()), useToast: () => toast }));
vi.mock("@/lib/api", () => {
  class ApiError extends Error { constructor(public status: number, message: string) { super(message); } }
  return {
    ApiError,
    auth: { get: () => "t", set: () => {}, clear: () => {} },
    api: vi.fn(async (path: string) => {
      calls.push(path);
      if (path === "/api/payments/config") return { client_id: "cid", currency: "USD", configured: true, inr_rate: "83.00", environment: "sandbox" };
      if (path === "/api/payments/capture") return capture();
      if (path === "/api/payments/reconcile") return { payment_status: "PENDING" };
      if (path.startsWith("/api/transactions/")) return detail;
      return [{ id: "p1", product_name: "Lite 13", merchant: "M", agent_name: "A", amount: "1", currency: "INR", state: "PAYPAL_ORDER_CREATED", created_at: "2026-01-01T00:00:00Z" }];
    }),
  };
});
import Transactions from "@/app/(app)/transactions/page";
import { PayPalCheckout } from "@/components/shopping/PayPalCheckout";
import { ApiError } from "@/lib/api";

const buttons = vi.fn();
beforeEach(() => {
  toast.mockReset(); buttons.mockReset(); calls.length = 0;
  buttons.mockImplementation(() => ({ render: async () => {}, close: () => {} }));
  (window as unknown as { paypal: unknown }).paypal = { Buttons: buttons };
  document.getElementById("paypal-sdk")?.remove();
  const s = document.createElement("script"); s.id = "paypal-sdk"; document.body.appendChild(s);
});

async function approve(restart = vi.fn()) {
  const onDone = vi.fn();
  render(<PayPalCheckout proposalId="p1" onDone={onDone} />);
  await waitFor(() => expect(buttons).toHaveBeenCalled());
  await buttons.mock.calls[0][0].onApprove({ orderID: "O1" }, { restart });
  return { onDone, restart };
}

describe("capture outcomes", () => {
  it("never reports an unconfirmed payment as captured", async () => {
    capture = async () => ({ payment_status: "PENDING" });
    const { onDone } = await approve();
    expect(toast.mock.calls[0][1]).toMatch(/not confirmed yet/i);
    expect(onDone).toHaveBeenCalled();
  });
  it("restarts PayPal checkout when the funding source is declined", async () => {
    capture = async () => { throw new (ApiError as unknown as new (s: number, m: string) => Error)(402, "declined"); };
    const { onDone, restart } = await approve();
    expect(restart).toHaveBeenCalled();
    expect(onDone).not.toHaveBeenCalled();
  });
});

describe("Transactions detail with a payment in flight", () => {
  const base = { id: "p1", product_name: "Lite 13", merchant: "M", amount: "1", currency: "INR", state: "PAYPAL_ORDER_CREATED",
    proposal: { decision_explanation: { checks: [] }, risk: null, governance: null }, receipt: null, audit: [] };
  async function open(status: string) {
    detail = { ...base, payment_order: { paypal_order_id: "O1", status } };
    render(<Transactions />);
    fireEvent.click(await screen.findByText("Lite 13"));
  }
  it("hides pay and cancel, and offers a status check", async () => {
    await open("UNKNOWN");
    fireEvent.click(await screen.findByRole("button", { name: "Check payment status" }));
    await waitFor(() => expect(calls).toContain("/api/payments/reconcile"));
    expect(screen.queryByRole("button", { name: "Cancel this proposal" })).toBeNull();
    expect(screen.queryByTestId("paypal-buttons")).toBeNull();
  });
  it("shows manual review for a mismatch, with no retry", async () => {
    await open("MISMATCH");
    expect(await screen.findByText(/manual review/i)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Check payment status" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Cancel this proposal" })).toBeNull();
  });
});
