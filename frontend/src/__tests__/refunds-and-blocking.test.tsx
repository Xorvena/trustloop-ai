import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

let orderStatus: string | null;
let createError: { status: number; code: string } | null;
let rows: Record<string, unknown>[];
let detail: Record<string, unknown>;
const calls: string[] = [];
vi.mock("@/lib/api", () => {
  class ApiError extends Error { constructor(public status: number, public code: string, message: string) { super(message); } }
  return {
    ApiError,
    auth: { get: () => "t", set: () => {}, clear: () => {} },
    api: vi.fn(async (path: string) => {
      calls.push(path);
      if (path === "/api/payments/config") return { client_id: "cid", currency: "USD", configured: true, inr_rate: "83.00", environment: "sandbox" };
      if (path === "/api/proposals/p1") return { payment_order_status: orderStatus };
      if (path === "/api/payments/create-order") { if (createError) throw new ApiError(createError.status, createError.code, "busy"); return { paypal_order_id: "O1" }; }
      if (path === "/api/payments/reconcile") return { payment_status: "PARTIALLY_REFUNDED", refund_check: "ok" };
      if (path.startsWith("/api/transactions/")) return detail;
      return rows;
    }),
  };
});
import Transactions from "@/app/(app)/transactions/page";
import { PayPalCheckout } from "@/components/shopping/PayPalCheckout";

const buttons = vi.fn();
const row = { id: "p1", product_name: "Lite 13", merchant: "M", agent_name: "A", agent_id: "AG", amount: "1", currency: "INR", decision: null, state: "PAYPAL_ORDER_CREATED", payment_status: null, created_at: "2026-01-01T00:00:00Z" };
beforeEach(() => {
  orderStatus = null; createError = null; rows = []; calls.length = 0;
  buttons.mockReset(); buttons.mockImplementation(() => ({ render: async () => {}, close: () => {} }));
  (window as unknown as { paypal: unknown }).paypal = { Buttons: buttons };
  document.getElementById("paypal-sdk")?.remove();
  const s = document.createElement("script"); s.id = "paypal-sdk"; document.body.appendChild(s);
});

describe("checkout is blocked while a payment is unresolved (Shop, Approvals and Transactions share this component)", () => {
  it.each([["CAPTURING", /processing payment/i], ["UNKNOWN", /awaiting confirmation/i], ["MISMATCH", /needs review/i]])("%s", async (status, text) => {
    orderStatus = status;
    render(<PayPalCheckout proposalId="p1" onDone={() => {}} />);
    expect(await screen.findByText(text)).toBeInTheDocument();
    expect(screen.queryByTestId("paypal-buttons")).toBeNull();
    expect(buttons).not.toHaveBeenCalled();
  });
  it("still renders buttons for a payable order", async () => {
    orderStatus = "CREATED";
    render(<PayPalCheckout proposalId="p1" onDone={() => {}} />);
    await waitFor(() => expect(buttons).toHaveBeenCalled());
  });
  it("switches to the notice when the backend refuses a second checkout", async () => {
    createError = { status: 409, code: "payment_in_flight" };
    render(<PayPalCheckout proposalId="p1" onDone={() => {}} />);
    await waitFor(() => expect(buttons).toHaveBeenCalled());
    await expect(buttons.mock.calls[0][0].createOrder()).rejects.toThrow();
    expect(await screen.findByText(/processing payment/i)).toBeInTheDocument();
  });
});

describe("Transactions", () => {
  it("shows the same unresolved label in the list and the CSV, never 'Not paid yet'", async () => {
    rows = [{ ...row, id: "a", payment_order_status: "CAPTURING" }, { ...row, id: "b", payment_order_status: "UNKNOWN" },
      { ...row, id: "c", payment_order_status: "MISMATCH" }, { ...row, id: "d", state: "CAPTURED", payment_status: "PARTIALLY_REFUNDED", payment_order_status: "COMPLETED" }];
    let csv: Blob | null = null;
    URL.createObjectURL = vi.fn((b: Blob) => { csv = b; return "blob:x"; }) as unknown as typeof URL.createObjectURL;
    URL.revokeObjectURL = vi.fn();
    vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
    render(<Transactions />);
    for (const label of ["Processing payment", "Awaiting confirmation", "Needs review"]) expect(await screen.findByText(label)).toBeInTheDocument();
    expect(screen.queryByText("Not paid yet")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Export CSV" }));
    const text = await new Promise<string>((r) => { const f = new FileReader(); f.onload = () => r(String(f.result)); f.readAsText(csv!); });
    for (const label of ["Processing payment", "Awaiting confirmation", "Needs review", "PARTIALLY_REFUNDED"]) expect(text).toContain(`"${label}"`);
  });
  it("shows refunds, warns when verification is needed and offers a re-check", async () => {
    rows = [{ ...row, state: "CAPTURED", payment_status: "PARTIALLY_REFUNDED" }];
    detail = { ...rows[0], proposal: { decision_explanation: { checks: [] }, risk: null, governance: null }, audit: [], receipt: { paypal_capture_id: "C1" },
      payment_order: { paypal_order_id: "O1", status: "COMPLETED" }, refunds: [{ id: "REF1", amount: "10.00", currency: "USD", status: "COMPLETED", created_at: "2026-01-02T00:00:00Z" }],
      verification_needed: [{ kind: "refund_watch_failing", since: "2026-01-02T00:00:00Z" }] };
    render(<Transactions />);
    fireEvent.click(await screen.findByText("Lite 13"));
    expect(await screen.findByText("REF1")).toBeInTheDocument();
    expect(screen.getByText(/USD 10\.00/)).toBeInTheDocument();
    expect(screen.getByText(/needs verification/i)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Check for refunds" }));
    await waitFor(() => expect(calls).toContain("/api/payments/reconcile"));
  });
});
