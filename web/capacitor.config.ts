interface CapacitorAppConfig {
  appId: string;
  appName: string;
  webDir: string;
  server?: {
    url?: string;
    cleartext?: boolean;
    androidScheme?: string;
  };
  plugins?: Record<string, Record<string, unknown>>;
}

const serverUrl = process.env.CAPACITOR_SERVER_URL?.trim();

const config: CapacitorAppConfig = {
  appId: "io.leadbrain.mobile",
  appName: "Lead-Brain",
  webDir: ".next/standalone",
  server: serverUrl
    ? {
        url: serverUrl,
        cleartext: serverUrl.startsWith("http://127.0.0.1") || serverUrl.startsWith("http://localhost"),
        androidScheme: "https",
      }
    : {
        androidScheme: "https",
      },
  plugins: {
    Keyboard: {
      resize: "body",
    },
  },
};

export default config;
