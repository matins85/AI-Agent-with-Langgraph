/**
 * Antd theme configuration.
 *
 * All color/typography tokens are derived from the CSS variables in index.css
 * so one source of truth drives everything (antd components + custom markup).
 */
import type { ThemeConfig } from 'antd'

export const theme: ThemeConfig = {
  cssVar: true,
  hashed: false,
  token: {
    // Brand
    colorPrimary: '#2B5F3F',
    colorInfo: '#2B5F3F',
    colorSuccess: '#2B5F3F',
    colorWarning: '#C78A37',
    colorError: '#B04547',

    // Surface
    colorBgLayout: '#FAFAF7',
    colorBgContainer: '#FFFFFF',
    colorBgElevated: '#FFFFFF',

    // Text
    colorText: '#1C1C1A',
    colorTextSecondary: '#6B6964',
    colorTextTertiary: '#9A9892',
    colorTextDescription: '#6B6964',

    // Borders — the central design device
    colorBorder: '#E5E3DC',
    colorBorderSecondary: '#EDEBE3',
    lineWidth: 1,

    // Shape
    borderRadius: 6,
    borderRadiusSM: 4,
    borderRadiusLG: 10,

    // Typography
    fontFamily:
      '"Inter", -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif',
    fontFamilyCode:
      '"JetBrains Mono", ui-monospace, "SF Mono", Consolas, monospace',
    fontSize: 14,

    // No drop shadows — let hairline borders carry hierarchy
    boxShadow: 'none',
    boxShadowSecondary: 'none',
    boxShadowTertiary: 'none',

    // Motion — short + restrained
    motionDurationFast: '0.1s',
    motionDurationMid: '0.18s',
    motionDurationSlow: '0.25s',

    // Controls
    controlHeight: 36,
    controlHeightSM: 30,
    controlHeightLG: 44,
  },
  components: {
    Button: {
      primaryShadow: 'none',
      defaultShadow: 'none',
      dangerShadow: 'none',
      fontWeight: 500,
    },
    Card: {
      borderRadiusLG: 10,
      paddingLG: 20,
    },
    Input: {
      paddingBlock: 8,
    },
    Modal: {
      borderRadiusLG: 10,
    },
    Layout: {
      bodyBg: '#FAFAF7',
      siderBg: '#FAFAF7',
      headerBg: '#FAFAF7',
    },
    Menu: {
      itemBg: 'transparent',
      itemSelectedBg: '#EDEBE3',
      itemSelectedColor: '#1C1C1A',
      itemHoverBg: '#F2F0E9',
      itemColor: '#6B6964',
      itemHoverColor: '#1C1C1A',
      itemHeight: 36,
      itemBorderRadius: 6,
    },
    Table: {
      borderColor: '#E5E3DC',
      headerBg: '#F2F0E9',
      headerColor: '#6B6964',
      rowHoverBg: '#FAFAF7',
    },
    Tag: {
      defaultBg: '#F2F0E9',
      defaultColor: '#1C1C1A',
    },
  },
}
