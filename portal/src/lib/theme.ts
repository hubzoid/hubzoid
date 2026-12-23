// Hubzoid brand theme for Ant Design, built from the SDK's built-in theme
// (hubzoid/chat/hubzoid-theme.json, Hubzoid Studio's app theme export): one
// accent, Inter + JetBrains Mono, 1px borders, no shadows. Light and dark. The
// active theme revision from /api/chat/theme is layered on top in useThemeMode.
import { theme as antdTheme, type ThemeConfig } from "antd";
import { useEffect } from "react";
import studio from "../../../hubzoid/chat/hubzoid-theme.json";
import { antdTokens, loadAccount, loadPublic, setMode, usePresentation } from "./presentation";

const SANS =
  'Inter, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif';
const MONO =
  '"JetBrains Mono", ui-monospace, SFMono-Regular, "SF Mono", Menlo, Consolas, monospace';

type Palette = (typeof studio.palettes)["light"];

/** The Console's base Ant Design theme for one palette. */
function build(p: Palette, dark: boolean): ThemeConfig {
  return {
    algorithm: dark ? antdTheme.darkAlgorithm : antdTheme.defaultAlgorithm,
    token: {
      colorPrimary: p.action,
      colorPrimaryHover: p.actionHover,
      colorPrimaryActive: p.actionActive,
      colorTextLightSolid: p.actionText,
      // One accent: informational messages use the brand orange, never blue.
      colorInfo: p.action,
      colorSuccess: p.successText,
      colorWarning: p.warningText,
      colorError: p.danger,
      colorLink: p.link,
      colorLinkHover: p.actionHover,
      borderRadius: studio.shape.controlRadius,
      borderRadiusLG: studio.shape.cardRadius,
      borderRadiusSM: 6,
      fontFamily: SANS,
      fontFamilyCode: MONO,
      fontSize: studio.typography.baseSize,
      wireframe: false,
      // No shadows in V1.
      boxShadow: "none",
      boxShadowSecondary: "none",
      boxShadowTertiary: "none",
      colorText: p.text,
      colorTextSecondary: p.mutedText,
      colorBorder: p.border,
      colorBorderSecondary: p.borderSoft,
      colorBgLayout: p.surface,
      colorBgContainer: p.elevated,
      colorBgElevated: p.elevated,
      // The algorithms derive muddy tints from the seeds; pin the soft tokens
      // so alerts read as success, warning, error and info.
      colorSuccessText: p.successText,
      colorSuccessBg: p.successBackground,
      colorSuccessBorder: p.successBorder,
      colorWarningText: p.warningText,
      colorWarningTextHover: p.warningText,
      colorWarningTextActive: p.warningText,
      colorWarningBg: p.warningBackground,
      colorWarningBorder: p.warningBorder,
      colorErrorText: p.errorText,
      colorErrorBg: p.errorBackground,
      colorErrorBorder: p.errorBorder,
      colorInfoText: p.infoText,
      colorInfoBg: p.infoBackground,
      colorInfoBorder: p.infoBorder,
    },
    components: {
      Button: { colorPrimary: p.action, colorPrimaryHover: p.actionHover, colorPrimaryActive: p.actionActive, primaryColor: p.actionText },
      Alert: { withDescriptionPadding: 12, withDescriptionIconSize: 16 },
      Table: { headerBg: p.surface },
      Layout: { bodyBg: p.surface, siderBg: p.elevated, headerBg: p.elevated },
      Card: { colorBgContainer: p.elevated },
      Menu: { itemSelectedBg: p.actionSoft, itemSelectedColor: p.link },
    },
  };
}

export const lightTheme: ThemeConfig = build(studio.palettes.light, false);
export const darkTheme: ThemeConfig = build(studio.palettes.dark, true);

export type Mode = import("./presentation").Appearance;

/** The Console's theme: the shared presentation state (light, dark, OLED or
 *  system; account preference, then device, then deployment default) and the
 *  active theme revision's tokens layered on the Studio base theme, so the
 *  Console renders the same revision as the chat. */
export function useThemeMode(): {
  mode: Mode;
  setMode: (m: Mode) => void;
  isDark: boolean;
  config: ThemeConfig;
} {
  const view = usePresentation();
  useEffect(() => {
    void loadPublic().then(loadAccount);
  }, []);
  const base = view.dark ? darkTheme : lightTheme;
  const tokens = antdTokens(view);
  const palette = view.theme?.palettes?.[view.resolved];
  // The Studio base theme pins some component colours to the Hubzoid accent:
  // replace them with the active revision's tokens so the Console matches chat.
  const components: ThemeConfig["components"] = palette
    ? {
        ...base.components,
        Menu: { ...(base.components?.Menu ?? {}), itemSelectedBg: palette.actionSoft, itemSelectedColor: palette.link },
        Button: { ...(base.components?.Button ?? {}), colorPrimary: palette.action, colorPrimaryHover: palette.actionHover,
                  colorPrimaryActive: palette.actionActive, primaryColor: palette.actionText },
        Table: { ...(base.components?.Table ?? {}), headerBg: palette.surface },
        Layout: { ...(base.components?.Layout ?? {}), bodyBg: palette.canvas, siderBg: palette.elevated, headerBg: palette.elevated },
        Card: { ...(base.components?.Card ?? {}), colorBgContainer: palette.elevated },
      }
    : base.components;
  const algorithm = view.density === "compact"
    ? [view.dark ? antdTheme.darkAlgorithm : antdTheme.defaultAlgorithm, antdTheme.compactAlgorithm]
    : base.algorithm;
  const config: ThemeConfig = tokens
    ? { ...base, algorithm, token: { ...base.token, ...tokens }, components }
    : { ...base, algorithm };
  return { mode: view.mode, setMode, isDark: view.dark, config };
}
