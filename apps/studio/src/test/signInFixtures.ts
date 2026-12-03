// What each shipped identity plug-in declares, as GET /api/v1/iam/capabilities answers it (`me.sign_in`).
import type { IamSignIn } from "@/lib/iam";

const declared = (display_name: string, label: string, over: Partial<IamSignIn> = {}): IamSignIn => ({
  display_name, label, account_url: null, personal_api_keys: false, connected_accounts: false, ...over,
});

export const ZITADEL_ISSUER = "https://auth.example.test";

export const SIGN_IN: Record<string, IamSignIn> = {
  zitadel: declared("ZITADEL", "ZITADEL single sign-on", { account_url: `${ZITADEL_ISSUER}/ui/console/users/me`, personal_api_keys: true, connected_accounts: true }),
  localadmin: declared("Built-in admin", "Built-in admin account", { personal_api_keys: true, connected_accounts: true }),
  "cf-access": declared("Access", "Cloudflare Access"),
  "loopback-dev": declared("Loopback dev", "Dev bearer (SSH loopback)"),
  "api-key": declared("API key", "API key"),
};
