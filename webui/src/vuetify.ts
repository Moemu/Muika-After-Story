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
          background: '#F2F5F8',
          surface: '#FFFFFF',
          'surface-variant': '#EAF0F5',
          'on-background': '#203144',
          'on-surface': '#203144',
          'on-surface-variant': '#4C6276',
          primary: '#945444',
          'on-primary': '#FFFFFF',
          secondary: '#486D85',
          success: '#216949',
          error: '#A12843',
          'on-error': '#FFFFFF',
          warning: '#8C4A17',
        },
      },
      muikaDark: {
        dark: true,
        colors: {
          background: '#171D24',
          surface: '#202830',
          'surface-variant': '#293440',
          'on-background': '#E7EDF3',
          'on-surface': '#E7EDF3',
          'on-surface-variant': '#BAC7D4',
          primary: '#E3A48A',
          'on-primary': '#2F1A14',
          secondary: '#8DB6CC',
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
