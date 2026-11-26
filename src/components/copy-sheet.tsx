import * as Clipboard from 'expo-clipboard';
import { useState, type ReactNode } from 'react';
import { ActionSheetIOS, Modal, Platform, Pressable, StyleSheet, TextInput, View } from 'react-native';
import { useSafeAreaInsets } from 'react-native-safe-area-context';

import { Press, T } from '@/components/ui';
import { Colors, Radius } from '@/constants/theme';
import { haptic } from '@/lib/haptics';

export function copyText(text: string) {
  return Clipboard.setStringAsync(text).then(() => haptic.success()).catch(() => {});
}

/** The message's text in a native text view: any part can be selected and copied. */
function SelectSheet({ text, visible, onClose }: { text: string; visible: boolean; onClose: () => void }) {
  const insets = useSafeAreaInsets();
  return (
    <Modal visible={visible} animationType="slide" presentationStyle="pageSheet" onRequestClose={onClose}>
      <View style={[styles.sheet, { paddingBottom: insets.bottom + 12 }]}>
        <View style={styles.head}>
          <Press onPress={() => copyText(text)} feedback="none" style={styles.headButton} accessibilityRole="button" accessibilityLabel="Скопировать все">
            <T weight="600">Скопировать все</T>
          </Press>
          <Press onPress={onClose} feedback="tap" style={styles.headButton} accessibilityRole="button" accessibilityLabel="Готово">
            <T weight="600">Готово</T>
          </Press>
        </View>
        <TextInput
          value={text}
          editable={false}
          multiline
          scrollEnabled
          contextMenuHidden={false}
          style={styles.text}
          accessibilityLabel="Текст сообщения"
        />
      </View>
    </Modal>
  );
}

/**
 * A message that can be copied: long press → «Скопировать» (the whole text) or
 * «Выделить текст» (a sheet where any part can be selected). Selectable <Text>
 * inside the inverted chat list did not let anything be copied on the iPhone.
 */
export function Copyable({ text, children, style }: { text: string; children: ReactNode; style?: object }) {
  const [selecting, setSelecting] = useState(false);
  const onLongPress = () => {
    if (!text) return;
    haptic.select();
    if (Platform.OS !== 'ios') {
      copyText(text);
      return;
    }
    ActionSheetIOS.showActionSheetWithOptions(
      { options: ['Скопировать', 'Выделить текст', 'Отмена'], cancelButtonIndex: 2, userInterfaceStyle: 'dark' },
      (index) => {
        if (index === 0) copyText(text);
        if (index === 1) setSelecting(true);
      },
    );
  };
  return (
    <>
      <Pressable onLongPress={onLongPress} delayLongPress={380} style={style} accessibilityHint="Долгое нажатие: скопировать или выделить текст">
        {children}
      </Pressable>
      {selecting ? <SelectSheet text={text} visible onClose={() => setSelecting(false)} /> : null}
    </>
  );
}

const styles = StyleSheet.create({
  sheet: { flex: 1, backgroundColor: Colors.background },
  head: { flexDirection: 'row', justifyContent: 'space-between', alignItems: 'center', paddingHorizontal: 8, paddingTop: 10, paddingBottom: 4 },
  headButton: { paddingHorizontal: 12, paddingVertical: 10, borderRadius: Radius.sm },
  text: { flex: 1, paddingHorizontal: 18, paddingTop: 8, color: Colors.text, fontSize: 17, lineHeight: 24, textAlignVertical: 'top' },
});
