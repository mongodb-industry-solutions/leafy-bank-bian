import "../globals.css";
import { Providers } from "../providers";

export const dynamic = "force-dynamic";

export default function BankLoginLayout({ children }) {
  const showPaymentsAnalyst = process.env.SHOW_PAYMENTS_ANALYST !== "false";

  return (
    <html lang="en">
      <body>
        <Providers showPaymentsAnalyst={showPaymentsAnalyst}>
          <div className="appContent">{children}</div>
        </Providers>
      </body>
    </html>
  );
}