<script setup lang="ts">
import { ref } from 'vue'
import type { AuthStatus } from '../shared'
import { errorText, request, setAuth } from './store'

const props = defineProps<{ initial?: boolean }>()
const emit = defineEmits<{ saved: []; cancel: [] }>()
const currentPassword = ref('')
const password = ref('')
const confirmation = ref('')
const error = ref('')
const busy = ref(false)

async function save() {
  if (busy.value) return
  if (password.value !== confirmation.value) {
    error.value = '两次输入的新密码不一致'
    return
  }
  busy.value = true
  error.value = ''
  try {
    const session = await request<AuthStatus>('auth/password', {
      password: password.value,
      currentPassword: props.initial ? undefined : currentPassword.value,
    })
    setAuth(session)
    emit('saved')
  } catch (err) {
    error.value = errorText(err)
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <form class="password-form" @submit.prevent="save">
    <VTextField
      v-if="!initial"
      v-model="currentPassword"
      label="当前密码"
      type="password"
      autocomplete="current-password"
      required
      :readonly="busy"
    />
    <VTextField
      v-model="password"
      label="新密码"
      type="password"
      autocomplete="new-password"
      hint="至少 8 个字符，包含字母和数字。可以使用特殊字符。"
      persistent-hint
      required
      :readonly="busy"
    />
    <VTextField
      v-model="confirmation"
      label="确认新密码"
      type="password"
      autocomplete="new-password"
      required
      :readonly="busy"
    />
    <VAlert v-if="error" type="error">{{ error }}</VAlert>
    <footer v-if="!initial">
      <VBtn type="button" class="cancel-action" :disabled="busy" @click="emit('cancel')">取消</VBtn>
      <VBtn type="submit" color="primary" variant="flat" :loading="busy">保存密码</VBtn>
    </footer>
    <VBtn v-else type="submit" color="primary" variant="flat" :loading="busy">设置密码</VBtn>
  </form>
</template>

<style scoped>
.password-form {
  display: grid;
  gap: 14px;
}
</style>
