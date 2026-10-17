import tseslint from 'typescript-eslint'
import hooks from 'eslint-plugin-react-hooks'

// TypeScript's strict/noUnused checks run in the build; lint checks runtime hazards.
export default [{
  files: ['src/**/*.{ts,tsx}'],
  languageOptions: { parser: tseslint.parser, parserOptions: { ecmaFeatures: { jsx: true } } },
  plugins: { 'react-hooks': hooks, '@typescript-eslint': tseslint.plugin },
  rules: {
    'constructor-super': 'error', 'for-direction': 'error', 'getter-return': 'error',
    'no-async-promise-executor': 'error', 'no-constant-binary-expression': 'error',
    'no-dupe-args': 'error', 'no-dupe-else-if': 'error', 'no-duplicate-case': 'error',
    'no-fallthrough': 'error', 'no-unreachable': 'error', 'no-unsafe-finally': 'error',
    'valid-typeof': 'error', 'use-isnan': 'error', 'eqeqeq': ['error', 'smart'],
    'react-hooks/rules-of-hooks': 'error',
  },
}]
