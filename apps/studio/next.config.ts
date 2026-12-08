import type { NextConfig } from "next";

// Same-origin API access. The browser calls `/api/v1/...` on the origin that served Studio (the image is built
// with NEXT_PUBLIC_EAP_API_URL empty). Behind an ingress, `/api/` can go straight to the API Service;
// when Studio is reached directly (the SSH tunnel) this rewrite forwards the same calls to
// the API. Next bakes rewrite destinations into the build (routes-manifest), so EAP_API_INTERNAL_URL is a BUILD-time
// setting (a Dockerfile ARG defaulting to `http://api:8000`, the API Service of the pod's own namespace); unset, as in `next dev`, there is no rewrite.
const apiInternalUrl = (process.env.EAP_API_INTERNAL_URL ?? "").replace(/\/+$/, "");

const nextConfig: NextConfig = {
  output: "standalone",
  // gzip buffers a server-sent event stream; an ingress or proxy can compress public traffic.
  compress: false,
  // The rewrite proxy cuts a proxied request after 30 s by default, which would end a run's SSE stream.
  experimental: { proxyTimeout: 60 * 60 * 1000 },
  async rewrites() {
    if (!apiInternalUrl) return [];
    return [
      { source: "/api/:path*", destination: `${apiInternalUrl}/api/:path*` },
      // OAuth clients look for the MCP endpoint's protected-resource metadata at the origin's root
      // (RFC 9728: `/.well-known/oauth-protected-resource/<resource path>`). It exists only when MCP OAuth is on.
      { source: "/.well-known/oauth-protected-resource/:path*", destination: `${apiInternalUrl}/.well-known/oauth-protected-resource/:path*` },
      // The authorization server's metadata for the issuer `/api/v1/mcp-oauth` (RFC 8414 puts the path after the well-known).
      { source: "/.well-known/oauth-authorization-server/:path*", destination: `${apiInternalUrl}/.well-known/oauth-authorization-server/:path*` },
    ];
  },
};

export default nextConfig;
