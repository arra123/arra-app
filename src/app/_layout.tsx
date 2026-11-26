import { Platform, Pressable, Text, View } from 'react-native';
import { DarkTheme, Stack, ThemeProvider, type ErrorBoundaryProps } from 'expo-router';
import { StatusBar } from 'expo-status-bar';
import * as Updates from 'expo-updates';
import { useEffect } from 'react';
import { GestureHandlerRootView } from 'react-native-gesture-handler';
import { KeyboardProvider } from 'react-native-keyboard-controller';
import { SafeAreaProvider } from 'react-native-safe-area-context';

import { SplashOverlay, type SplashVariant } from '@/components/splash-overlay';
import { Colors } from '@/constants/theme';
import { ForegroundNoticeStrip } from '@/components/foreground-notice';
import { startOutbox } from '@/ara/outbox';
import { DictationProvider } from '@/lib/dictation';
import { AuthProvider, useAuth } from '@/lib/auth';

/** Last line of defence: an error anywhere shows this instead of closing the app. */
export function ErrorBoundary({ retry }: ErrorBoundaryProps) {
  return (
    <View style={{ flex: 1, backgroundColor: Colors.background, alignItems: 'center', justifyContent: 'center', gap: 16, padding: 32 }}>
      <Text style={{ color: Colors.text, fontSize: 17, fontWeight: '600', textAlign: 'center' }}>Что-то пошло не так</Text>
      <Pressable onPress={() => retry()} accessibilityRole="button" style={{ paddingHorizontal: 16, height: 36, borderRadius: 18, backgroundColor: Colors.text, justifyContent: 'center' }}>
        <Text style={{ color: Colors.background, fontWeight: '600' }}>Повторить</Text>
      </Pressable>
    </View>
  );
}

const theme = {
  ...DarkTheme,
  colors: {
    ...DarkTheme.colors,
    background: Colors.background,
    card: Colors.background,
    text: Colors.text,
    border: Colors.separator,
    primary: Colors.text,
  },
};

// the preview on a computer can ask for a splash variant: /?splash=wave
const SPLASH_FROM_URL = (Platform.OS === 'web' && typeof window !== 'undefined'
  ? new URLSearchParams(window.location.search).get('splash') : null) as SplashVariant | null;

function Splash() {
  const { loading } = useAuth();
  return <SplashOverlay ready={!loading} variant={SPLASH_FROM_URL ?? 'roll'} />;
}

function Gate() {
  const { user, loading } = useAuth();
  // photos and messages left unsent last time go on by themselves
  useEffect(() => { if (!loading && user) startOutbox(); }, [loading, user]);
  return (
    <Stack screenOptions={{ headerShown: false, animation: 'fade', contentStyle: { backgroundColor: Colors.background } }}>
      <Stack.Protected guard={loading}>
        <Stack.Screen name="loading" />
      </Stack.Protected>
      <Stack.Protected guard={!loading && !user}>
        <Stack.Screen name="sign-in" />
      </Stack.Protected>
      <Stack.Protected guard={!loading && !!user}>
        <Stack.Screen name="(app)" />
      </Stack.Protected>
    </Stack>
  );
}

export default function RootLayout() {
  // Проверяем OTA-обновление при каждом запуске и применяем сразу
  useEffect(() => {
    if (__DEV__) return;
    (async () => {
      try {
        const res = await Updates.checkForUpdateAsync();
        if (res.isAvailable) {
          await Updates.fetchUpdateAsync();
          await Updates.reloadAsync();
        }
      } catch {
        // нет сети / уже последняя версия
      }
    })();
  }, []);

  return (
    <GestureHandlerRootView style={{ flex: 1, backgroundColor: Colors.background }}>
      <KeyboardProvider>
        <SafeAreaProvider>
          <ThemeProvider value={theme}>
            <AuthProvider>
              <StatusBar style="light" />
              <DictationProvider><Gate /></DictationProvider>
              <Splash />
              <ForegroundNoticeStrip />
            </AuthProvider>
          </ThemeProvider>
        </SafeAreaProvider>
      </KeyboardProvider>
    </GestureHandlerRootView>
  );
}
