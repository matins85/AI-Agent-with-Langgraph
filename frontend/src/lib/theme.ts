/**
 * Antd theme — 60-30-10 discipline.
 *
 *   60%  Canvas (bg-page, bg-surface)                — the room
 *   30%  Supports (text, borders, muted surfaces)    — the furniture
 *   10%  Accent (brand, CTAs, active rail, badges)   — the pop
 *
 * The 10% accent is used DELIBERATELY. If a color feels decorative, it's
 * noise — remove it or earn it. Hierarchy comes from hairline borders
 * and type weight, not from paint.
 *
 * All color tokens are derived from the CSS variables in index.css so
 * antd components and hand-written markup stay in sync.
 */
import type { ThemeConfig } from 'antd'

export const theme: ThemeConfig = {
  cssVar: true,
  hashed: false,
  token: {
    // === 10% — accent =====================================================
    colorPrimary: '#C04A2E',      // warm terracotta — the single pop
    colorInfo:    '#C04A2E',
    colorSuccess: '#2B6B47',      // used only on semantic status, not as accent
    colorWarning: '#C78A37',
    colorError:   '#B04547',

    // === 60% — canvas =====================================================
    colorBgLayout:    '#F7F7F5',  // page — slightly off-white, no warmth
    colorBgContainer: '#FFFFFF',  // cards, chat bubbles, inputs
    colorBgElevated:  '#FFFFFF',  // popovers, modals

    // === 30% — supports ===================================================
    colorText:            '#0E0E0C',
    colorTextSecondary:   '#5F5D58',
    colorTextTertiary:    '#8F8D87',
    colorTextDescription: '#5F5D58',
    colorBorder:          '#E8E6E0',
    colorBorderSecondary: '#EFEDE7',
    lineWidth: 1,

    // Shape — flat, with hairline borders doing the structural work
    borderRadius:   8,
    borderRadiusSM: 6,
    borderRadiusLG: 12,

    // Typography
    fontFamily:
      '"Inter", -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif',
    fontFamilyCode:
      '"JetBrains Mono", ui-monospace, "SF Mono", Consolas, monospace',
    fontSize: 14,

    // No drop shadows anywhere — hierarchy comes from hairlines
    boxShadow: 'none',
    boxShadowSecondary: 'none',
    boxShadowTertiary: 'none',

    motionDurationFast: '0.1s',
    motionDurationMid:  '0.18s',
    motionDurationSlow: '0.25s',

    controlHeight:   36,
    controlHeightSM: 30,
    controlHeightLG: 44,
  },
  components: {
    Button: {
      primaryShadow: 'none',
      defaultShadow: 'none',
      dangerShadow:  'none',
      fontWeight: 500,
      // Primary buttons USE the accent (10%) — filled terracotta.
      colorPrimary:       '#C04A2E',
      colorPrimaryHover:  '#A83E24',
      colorPrimaryActive: '#8F321C',
    },
    Card: {
      borderRadiusLG: 12,
      paddingLG: 20,
    },
    Input: {
      paddingBlock: 8,
      activeBorderColor: '#C04A2E',
      hoverBorderColor:  '#CFCCC3',
    },
    Modal: { borderRadiusLG: 12 },
    Layout: {
      bodyBg:   '#F7F7F5',
      siderBg:  '#F7F7F5',
      headerBg: '#F7F7F5',
    },
    Menu: {
      itemBg:            'transparent',
      itemSelectedBg:    '#FFFFFF',    // selected nav = surface pops out
      itemSelectedColor: '#0E0E0C',
      itemHoverBg:       '#F0EEE8',
      itemColor:         '#5F5D58',
      itemHoverColor:    '#0E0E0C',
      itemHeight: 36,
      itemBorderRadius: 8,
    },
    Table: {
      borderColor:  '#E8E6E0',
      headerBg:     '#F0EEE8',
      headerColor:  '#5F5D58',
      rowHoverBg:   '#F7F7F5',
    },
    Tag: {
      defaultBg:    '#F0EEE8',
      defaultColor: '#0E0E0C',
    },
    Tabs: {
      inkBarColor:     '#C04A2E',      // 10% — accent on active tab underline
      itemSelectedColor: '#0E0E0C',
      itemActiveColor: '#0E0E0C',
      itemHoverColor:  '#0E0E0C',
    },
    Switch: {
      colorPrimary:       '#C04A2E',   // 10% — accent on the ON state
      colorPrimaryHover:  '#A83E24',
    },
  },
}
