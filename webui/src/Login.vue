<script setup lang="ts">
import { ref } from 'vue'
import portrait from '../../assets/muika-icon.webp'
import type { AuthStatus } from '../shared'
import { auth, errorText, fault, request, setAuth } from './store'
import PasswordForm from './PasswordForm.vue'

const password = ref('')
const error = ref('')
const busy = ref(false)
async function login() {
  if (busy.value) return
  busy.value = true
  error.value = ''
  try {
    setAuth(await request<AuthStatus>('auth/login', { password: password.value }))
  } catch (err) {
    error.value = errorText(err)
  } finally {
    password.value = ''
    busy.value = false
  }
}
</script>

<template>
  <main class="login-page">
    <VCard class="panel login-card">
      <header>
        <VAvatar :image="portrait" :size="40" rounded="lg" />
        <h1>Muika WebUI</h1>
      </header>
      <VAlert v-if="fault" type="error">{{ fault }}</VAlert>
      <VProgressLinear v-else-if="!auth" indeterminate aria-label="正在检查登录状态" />
      <template v-else-if="auth.status === 'change-password'">
        <h2 class="mb-2">设置管理员密码</h2>
        <p class="muted mb-4">首次登录需要设置新密码。</p>
        <PasswordForm initial />
      </template>
      <form v-else class="login-form" @submit.prevent="login">
        <VTextField
          v-model="password"
          label="管理员密码"
          type="password"
          autocomplete="current-password"
          required
          :readonly="busy"
        />
        <VAlert v-if="error" type="error">{{ error }}</VAlert>
        <VBtn type="submit" color="primary" variant="flat" :loading="busy">登录</VBtn>
      </form>
    </VCard>
  </main>
</template>

<style scoped>
.login-page {
  min-height: 100dvh;
  display: grid;
  place-items: center;
  padding: 20px;
}
.login-card {
  width: min(100%, 400px);
}
.login-card > header {
  justify-content: flex-start;
}
.login-form {
  display: grid;
  gap: 14px;
}
</style>
