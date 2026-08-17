# video_digest 詳細ドキュメント

簡易的な使い方は [README.md](README.md) を参照。ここでは内部構造・アルゴリズム・設計判断をまとめる。

## 全体アーキテクチャ

```
highlight_digest.py  ← 検出・切り出し・結合ロジック(GUI非依存、CLIとしても動く)
        ↑ import
digest_gui.py         ← 上記をラップしたtkinter GUI(状態管理・タイムライン・プレビュー)
```

`digest_gui.py`は`highlight_digest`を`hd`としてimportし、解析・切り出し・結合の実処理はすべて`hd`側の関数に委譲している。GUI側は「パラメータの管理」「区間の可視化・手動編集」「進捗表示」に専念する設計。

## 検出アルゴリズム(`highlight_digest.py`)

### 1. スコア算出
- `analyze_audio(path, window)`: 音声のみをffmpegでPCM(16kHz mono)に変換し、`window`秒ごとのRMS音量を計算。映像を読まないので軽い。
- `analyze_motion(path, window, sample_fps=3.0)`: 映像を`sample_fps`(既定3fps)まで間引いて読み込み、連続フレーム間のオプティカルフロー(Farneback法、320x180に縮小してから計算)の平均マグニチュードを`window`秒ごとに集計。1〜2時間の動画でも現実的な時間で終わるよう間引いているが、それでも動画全体のデコードが必要なため数分かかることがあり、`progress_callback`で進捗を通知する。

### 2. 区間の決定(`compute_segments_from_scores`)
解析結果(スコア配列)から実際の区間を計算する部分は、解析処理そのものとは分離されている。GUI側でパラメータをスライダーで調整するたびに解析をやり直さずに済むようにするため。

処理の流れ:
1. 音量・動きそれぞれをz-score正規化(`zscore`: 平均0・標準偏差1に揃える。標準偏差がほぼ0の場合は全て0扱い)
2. `audio_weight * z(audio) + motion_weight * z(motion)` で合成スコアを作る
3. 合成スコアの上位`top_percent`%をハイライト候補とする(パーセンタイル閾値)
4. 閾値を超えている連続区間をSegmentへ変換
5. 各区間の前後に`pre_margin`/`post_margin`秒の余白を追加
6. 余白同士が`min_gap`秒以内で近接していれば結合
7. `min_len`未満の短すぎる区間は除外、`max_len`を超える区間は先頭から切り詰め

### 3. 切り出し(`cut_segment` / `cut_segment_safe`)
- 通常は高速シーク(`-ss`を`-i`の前に置く)で切り出す
- 高速シークがキーフレームの乱れた箇所に着地し、映像トラックが欠落した出力になることが実際にあった(検証済みの実例)。`cut_segment_safe`はこれを検知(`has_video_stream`でチェック)し、正確シーク(`-ss`を`-i`の後に置き、先頭からデコード。遅いが確実)で自動リトライする。それでも駄目な場合はその区間を除外して警告を出す。
- `target_resolution`/`target_fps`を渡すと`-vf scale=W:H,fps=FPS`で正規化してから切り出す。

### 4. 解像度・fpsの正規化ルール
複数動画の解像度・fpsが異なると、単純結合(`concat`, `-c copy`)で音ズレやデコードエラー(`non monotonically increasing dts`)が実際に発生することを検証済み。そのため既定で正規化を行う:
- 解像度: 1本目の動画の解像度に統一
- fps: 既定(`auto`)では入力動画の中の**最低fps**に統一(アップサンプリングによるフレーム複製の無駄を避けるため)。GUI/CLIどちらでも`--output-fps 30`のように最終出力のfpsだけ明示的に指定することもできる(編集自体は最低fpsで行い、最後の生成時だけ変換)

## GUI側の内部構造(`digest_gui.py`)

### 画面構成
①動画ファイル → ②解析開始 → ③自動検出パラメータ → ④検出区間プレビュー・編集(Treeview) → ⑤タイムライン → ⑥ダイジェスト生成、という番号付きセクションで構成。全セクションは`Canvas`+`Scrollbar`+内側`Frame`(`self.scroll_frame`)の中に入っており、画面サイズに関わらずスクロールで全項目にアクセスできる(内容が縦に長くウィンドウ内に収まりきらないため)。

### 状態管理
`DigestApp`が全状態を保持する単一クラス構成。主な内部状態:
- `video_paths`, `scores`(動画ごとの解析済みスコア), `durations`
- `segments`(動画ごとの区間リスト), `tree_row_map`(Treeview行↔区間の対応)
- `thumbnail_cache`(`(level, bucket)`キーのタイムライン用サムネイルキャッシュ), `segment_thumb_cache`
- `undo_stack`(区間編集のUndo用スナップショット)
- `vlc_instance`/`vlc_player`(埋め込みプレビュー、単一インスタンスをポップアップ間で使い回す)

### 背景処理とUIスレッド
解析(`_analyze_worker`)・サムネイル取得・ダイジェスト生成(`_generate_worker`)はすべて別スレッドで実行し、`queue.Queue`経由で進捗・結果をメインスレッドに渡す(`_poll_queue`が`root.after`で定期ポーリング)。Tkinterはメインスレッド以外からのUI操作ができないため。

### タイムラインの仕組み
- ズームレベルに応じてサムネイルの密度を切り替えるミップマップ的な仕組み(`_thumb_level`)。単にズーム倍率だけでなく実際のキャンバス幅からも密度を計算するため、ウィンドウを広げてもサムネイルが疎にならない
- ドラッグ操作は`_hit_test`で「区間端のリサイズ」「区間の移動」「タイムライン自体のパン(空白部分をドラッグ)」を判別する。以前は空白ドラッグで新規区間を作成する仕様だったが、誤操作が多いためパン操作に変更した経緯がある
- マウスホイールは通常時パン、Ctrl押下時はズーム(`_on_timeline_wheel`。`event.state & 0x0004`でCtrl判定)

### VLC埋め込みプレビュー
- ポップアップは同時に1つだけ(`open_preview_editor`で既存のものを閉じてから開く)
- **既知の癖**: `set_time()`(シーク)の直後に`set_pause()`を呼ぶ(あるいはその逆順)と、シーク位置が無効化されて0秒に戻ってしまうことがある(この環境のD3D11VAハードウェアデコードで確認)。そのため「一時停止 → 約100ms待機 → シーク → 検証してリトライ」という厳密な順序(`_after_load`→`_do_seek`→`_verify_seek`)を踏んでいる
- 音量は起動直後にいきなり大きな音が鳴らないよう、ロード中はミュートし、一時停止確認後に指定音量へ戻す
- 全体プレビュー(`open_overall_preview`)は`MediaListPlayer`で抽出区間だけを連続再生する。エンコードを介さないためほぼ即座に確認できる

### キーボード・マウス操作
- `bind_all`でメインウィンドウだけでなくポップアップにも効くようにしている(`bind`だとポップアップには効かない)
- Space/矢印/I/O/Delete/Ctrl+Zの各ショートカットは、テキスト入力中(`_is_typing_context`)は無効化される
- ボタンをクリックした後にフォーカスが残っていると、Space押下でボタンのネイティブ動作とアプリのショートカットが二重発火して相殺される問題があったため、`_release_button_focus`で操作後に明示的にフォーカスを外している
- マウスのサイドボタン(戻る/進む)は`<ButtonPress>`を汎用バインドし`event.num`で判定(`<Button-8>`等の数値バインドはTkでは"bad button number"エラーになるため)。このマシンでは戻る=4、進む=5(`diagnose_mouse_buttons.py`で実測)

### プロジェクトファイル形式(`.vdproj.json`)
```json
{
  "version": 1,
  "videos": [{"path": "...", "segments": [{"start": 1.0, "end": 5.0}]}],
  "params": {"top_percent": 15.0, "audio_weight": 0.5, ...},
  "output": "digest.mp4",
  "encoder": "libx264",
  "output_fps": "自動(編集時と同じ)",
  "normalize": true
}
```
動画パス・区間・パラメータ・出力設定のみを保存する。**解析結果のスコア自体もサムネイルも保存されない**ので、プロジェクトを開き直した際は自動検出パラメータの再適用(解析自体は不要、`apply_auto_detect`はスコアが無ければ動かないため実際には再解析が必要)が必要になる点に注意。

## 環境まわりのハマりどころ(実際に起きた問題と対処)

- **バッチファイルの文字コード**: `run_gui.bat`に日本語を書くと、UTF-8保存とcmd.exeの既定コードページ(Shift-JIS系)の不一致でパースが壊れることがあった。ASCIIのみで記述している
- **NVENC利用**: NVIDIAドライバが古い(610未満)とNVENCエンコードに失敗する。ドライバ更新で解決
- **ffmpegのPATH**: wingetでインストール直後は新しいターミナル/エディタの再起動が必要な場合がある

## 関連: AI意味分類ツールとの関係

`C:\WorkSpace\ai_scene\`に、このツールとは完全に独立したフォルダとして、VLM(Qwen3-VL)を使って「何が起きているか」を意味的に分類する発展版ツールが存在する。`ai_scene\classify_and_score.py`は`highlight_digest.py`の`analyze_motion`/`ffprobe_duration`を絶対パス経由で関数としてimportして再利用しているが、**このvideo_digestフォルダの側からai_sceneへの依存は一切ない**(一方向の参照)。video_digest単体で今まで通り完結して動作する。
