// Plain object (no imports) so it works without node_modules next to this file.
export default {
  server: { fs: { strict: false } },
  test: { globals: true, include: ["hidden.test.ts"] },
};
