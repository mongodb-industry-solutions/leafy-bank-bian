import "./globals.css";
import { Providers } from "./providers";
import AppShell from "@/components/AppShell/AppShell";


// TODO: Update metadata with actual demo details
export const metadata = {
  title: "Leafy Bank",
  description: "Industry Solutions Demo Template for NextJS",
};

export const dynamic = "force-dynamic";

export default function RootLayout({ children }) {
  // Read at runtime (server) — the BIAN explorer is a separate deployment.
  // Helm injects BIAN_MODEL_URL as container env; default to local docker-compose port.
  const bianModelUrl = process.env.BIAN_MODEL_URL || "http://localhost:8004";
  // Shown unless Helm sets SHOW_PAYMENTS_ANALYST=false (takes effect on pod restart).
  const showPaymentsAnalyst = process.env.SHOW_PAYMENTS_ANALYST !== "false";

  return (
    <html lang="en">
      <body>
        <Providers showPaymentsAnalyst={showPaymentsAnalyst}>
          <AppShell bianModelUrl={bianModelUrl}>{children}</AppShell>
        </Providers>
      </body>
    </html>
  );
}
