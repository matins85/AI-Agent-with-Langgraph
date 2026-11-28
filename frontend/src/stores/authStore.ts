import { create } from 'zustand'
import { persist } from 'zustand/middleware'
import axios from 'axios'
import { API_BASE_URL } from '@/lib/api'
import type { User } from '@/types'

interface AuthState {
  accessToken: string | null
  refreshToken: string | null
  user: User | null
  isLoading: boolean

  login: (email: string, password: string) => Promise<void>
  register: (email: string, username: string, password: string) => Promise<void>
  logout: () => void
  refresh: () => Promise<boolean>
  setUser: (user: User) => void
}

export const useAuthStore = create<AuthState>()(
  persist(
    (set, get) => ({
      accessToken: null,
      refreshToken: null,
      user: null,
      isLoading: false,

      login: async (email, password) => {
        set({ isLoading: true })
        try {
          const { data } = await axios.post(`${API_BASE_URL}/authentication/token`, {
            email,
            password,
          })
          set({
            accessToken: data.access,
            refreshToken: data.refresh,
          })
        } finally {
          set({ isLoading: false })
        }
      },

      register: async (email, username, password) => {
        set({ isLoading: true })
        try {
          await axios.post(`${API_BASE_URL}/authentication/registration/`, {
            email,
            username,
            password1: password,
            password2: password,
          })
          await get().login(email, password)
        } finally {
          set({ isLoading: false })
        }
      },

      logout: () => set({ accessToken: null, refreshToken: null, user: null }),

      refresh: async () => {
        const refreshToken = get().refreshToken
        if (!refreshToken) return false
        try {
          const { data } = await axios.post(`${API_BASE_URL}/authentication/token/refresh`, {
            refresh: refreshToken,
          })
          set({ accessToken: data.access })
          return true
        } catch {
          return false
        }
      },

      setUser: (user) => set({ user }),
    }),
    { name: 'chatbot-auth' }
  )
)
