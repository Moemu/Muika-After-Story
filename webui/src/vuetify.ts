import { createVuetify } from 'vuetify'
import { aliases, mdi } from 'vuetify/iconsets/mdi-svg'
import { zhHans } from 'vuetify/locale'
import 'vuetify/styles'

const field = { variant: 'outlined', density: 'compact', rounded: 'lg', hideDetails: 'auto' }

export default createVuetify({
  icons: { defaultSet: 'mdi', aliases, sets: { mdi } },
  locale: { locale: 'zhHans', fallback: 'en', messages: { zhHans } },
  display: { mobileBreakpoint: 'md' },
  theme: {
    defaultTheme: 'muikaLight',
    themes: {
      muikaLight: {
        dark: false,
        colors: {
          background: '#F7F1EC',
          surface: '#FFFDFB',
          'surface-variant': '#EFE4DC',
          'on-background': '#2E2320',
          'on-surface': '#2E2320',
          'on-surface-variant': '#6B5B52',
          primary: '#945444',
          'on-primary': '#FFFFFF',
          secondary: '#6F5548',
          'on-secondary': '#FFFFFF',
          success: '#216949',
          error: '#A12843',
          'on-error': '#FFFFFF',
          warning: '#8C4A17',
        },
      },
      muikaDark: {
        dark: true,
        colors: {
          background: '#1C1714',
          surface: '#27201C',
          'surface-variant': '#362C26',
          'on-background': '#F2E9E2',
          'on-surface': '#F2E9E2',
          'on-surface-variant': '#CBB9AC',
          primary: '#E3A48A',
          'on-primary': '#2F1A14',
          secondary: '#C9A27E',
          'on-secondary': '#2F1A14',
          success: '#8AD0AD',
          error: '#FDA5B7',
          'on-error': '#380C1C',
          warning: '#F2BC89',
        },
      },
    },
  },
  defaults: {
    VBtn: { variant: 'outlined', rounded: 'lg', flat: true },
    VCard: { variant: 'flat', rounded: 'lg' },
    VList: { density: 'compact' },
    VTextField: field,
    VTextarea: field,
    VSelect: field,
    VSwitch: { color: 'primary', density: 'compact', hideDetails: true },
    VChip: { size: 'small', variant: 'tonal' },
    VTabs: { color: 'primary', density: 'compact' },
    VAlert: { density: 'compact', variant: 'tonal', rounded: 'lg' },
    VProgressLinear: { color: 'primary', rounded: true },
  },
})
