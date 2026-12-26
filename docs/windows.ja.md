# vhotseat Windows版

[English](windows.md) | 日本語

vhotseatのWindows対応（実験的）の説明です。
ローカルLLM（Strata等）とComfyUIが、1枚のGPUのVRAMとRAMを交代で使うように調停します。
レンダーをキューしたらLLMをアンロードし、LLMに聞くときはComfyUIを解放します。
実行中の作業（生成中の回答、レンダー中のジョブ）は中断しません。

想定環境: Windows 10/11、RTX 4060 Ti 16GB、RAM 32GB、Strata（Qwen4）+ ComfyUI（MiniMax H3 / Krea 2）。

## 前提

- Python 3.10以上（[python.org](https://www.python.org/downloads/windows/) のインストーラで
  「Add python.exe to PATH」にチェック）
- NVIDIAドライバ（`nvidia-smi` がコマンドプロンプトで動くこと）
- StrataとComfyUIがそれぞれ単体で起動できること

## インストール

リポジトリのチェックアウトのルートで:

```powershell
py -m pip install .
vhotseat --help
```

`vhotseat` コマンドが見つからない場合は、Pythonの `Scripts` フォルダがPATHに入っていないので、
`py -m pip install --user .` の出力先を確認するか、フルパスで実行してください。
ComfyUIのguardノードは `vhotseat` をPATHから探します。見つからない環境では
環境変数 `VHOTSEAT_BIN` に `vhotseat.exe` のフルパスを設定してください。

## 設定

1. [`config.example.windows.yaml`](../config.example.windows.yaml) を `%APPDATA%\vhotseat\config.yaml` にコピーする
   （エクスプローラのアドレス欄に `%APPDATA%\vhotseat` と入れてフォルダを作る）。
2. StrataとComfyUIの起動コマンド（`service.command`）、作業フォルダ（`cwd`）、
   プロセス特定文字列（`vram.process`）を自分の環境に書き換える。
   普段手で起動しているコマンドをそのまま書くのが確実です。
3. Strata側の `strata.json` にゲートフックを設定する:

   ```json
   "lazy_load": true,
   "before_load": ["vhotseat", "gate", "strata"],
   "before_load_strict": true,
   "before_load_timeout_s": 90
   ```

4. ComfyUIのguardノードを入れる: ComfyUI-Managerで「vhotseat guard」を
   Registryからインストールする。または `integrations\comfyui\vhotseat_guard` フォルダを
   ComfyUIの `custom_nodes` の中にコピーする。その後ComfyUIを再起動する。
   起動ログに `vhotseat_guard: on` が出れば有効です。
5. 動作確認:

   ```powershell
   vhotseat doctor
   vhotseat switch strata   # Strataをロードさせる
   vhotseat switch comfy    # StrataをアンロードしてComfyUI側へ
   vhotseat status
   ```

## Windows版の仕組み（Linux版との違い）

- **サービス管理**: systemdの代わりに `service: {command: [...], cwd: ..., process: ...}` で
  起動コマンドを指定します。vhotseatが起動したpidは `%LOCALAPPDATA%\vhotseat\<名前>.pid` に
  記録され、再起動時はプロセスツリーごと終了してから起動し直します。
  手で起動したプロセスも、`process` の部分文字列で見つけて再起動できます。
- **プロセス特定**: cgroupが無いので `vram: {process: 部分文字列}` が必須です。
  コマンドラインは `NtQueryInformationProcess` で読みます。
- **プロセス別VRAM**: WDDMではNVML/nvidia-smiがプロセス別VRAMを返せないため、
  Windowsのパフォーマンスカウンタ `\GPU Process Memory(*)\Dedicated Usage`
  （タスクマネージャと同じ値）で補います。
- **RAM**: `GlobalMemoryStatusEx` で取得します。`min_available_ram_mib` は
  「空き物理メモリ」と比較されます。RAM 32GB機では設定例の24000から始めて、
  使うモデルのロード前後の空きRAMの減り具合を見て調整してください。
- **ロック**: `msvcrt.locking` によるバイト範囲ロックです。保持者のメモは
  ロックファイルの隣の `.holder` ファイルに書きます（Windowsではロック中の
  バイトが他プロセスから読めないため）。
- **パス**: 既定では設定は `%APPDATA%\vhotseat\config.yaml`、状態（ロック・pid・
  イベント・テレメトリ）は `%LOCALAPPDATA%\vhotseat\` です。exe隣に
  `config.yaml` を置くとポータブルモードになります（下記）。
  `VHOTSEAT_CONFIG` と `XDG_CONFIG_HOME` / `XDG_STATE_HOME` での上書きも効きます。

## ポータブルモード

環境変数で汚さず、フォルダ1つに全部まとめられます。`vhotseat.exe` の
隣に `config.yaml` を置くだけで、そのフォルダ自体がポータブルホームに
なります。マーカーや一段深いフォルダは不要で、`config.yaml` の存在
自体が有効化の意思表示です。

```
<ポータブルフォルダ>\
  vhotseat.exe
  config.yaml
  state\              switch.lock、<名前>.pid、events.jsonl、telemetry.db
  vhotseat.bat        汎用ラッパー（"%~dp0vhotseat.exe" %*）
  switch-comfy.bat    明示切替（相手を解放してからComfyUI）
  switch-strata.bat   明示切替（相手を解放してからStrata）
  switch-none.bat     GPU解放
  vhotseat-status.bat 状態表示
  start-comfy.bat     ComfyUI起動のみ（Strataはアンロードしない）
  start-strata.bat    Strata起動のみ（ComfyUIは解放しない）
```

bat雛形は [`portable\`](../portable/) に入っているので、ポータブルフォルダ直下に
全部コピーしてください。switch/status系は環境変数を一切書かず
`"%~dp0vhotseat.exe" ...` を呼ぶだけです。start系は起動とVRAM退避の
分離を守るため直接起動で、退避はguard（ComfyUIジョブ直前）と
before_load（Strataモデルロード時）に任せます。start系には
二重起動ガード（ポート応答チェック）、可視ログコンソール
（`cmd /k`）、GPUピン留め（`CUDA_DEVICE_ORDER=PCI_BUS_ID` と
`CUDA_VISIBLE_DEVICES`）が入っています。`CUDA_VISIBLE_DEVICES` は
実機で `nvidia-smi` を測った対象GPUのindexに合わせてください
（雛形の値は仮置きです）。ComfyUI/Strataのパスとポートも実機に
合わせて編集してください。

解決順は、明示的な上書き（`VHOTSEAT_CONFIG`、`XDG_CONFIG_HOME`、
`XDG_STATE_HOME`）→ exe隣の `config.yaml` → 補助の環境変数
`VHOTSEAT_HOME`（exe隣に置けない場合の逃げ道）→ 従来の
`%APPDATA%` / `%LOCALAPPDATA%` です。exe隣検出はWindowsのみで、
Linuxのパス解決は変わりません。

注意: pipで入れた `vhotseat.exe` はPythonパッケージを呼ぶ薄い
ランチャーなので、それをコピーするだけではPython側への依存が残り、
真にフォルダ完結にはなりません。フォルダごと持ち運びたい場合は
PyInstaller等でビルドした単体exeを置いてください（frozenビルドでも
exe隣検出は効きます）。pip版のまま使う場合は、`config.yaml` を
Scriptsフォルダに置くのではなく、ポータブルフォルダ側にexeへの
参照を置く形（guardの `vhotseat-bin.txt` やStrataの `before_load` に
ポータブルフォルダ内のexeフルパスを書く）にするか、補助の
`VHOTSEAT_HOME` を使ってください。

### 既存設定の移行

1. ComfyUI/Strataとvhotseatを使う作業を止める（ロック・pidをコピーしないため）。
2. ポータブルフォルダに `vhotseat.exe`（単体ビルド推奨）と起動batを置き、
   `%APPDATA%\vhotseat\config.yaml` を同じフォルダ直下にコピーする。
3. 履歴を引き継ぎたい場合だけ `%LOCALAPPDATA%\vhotseat\events.jsonl` と
   `telemetry.db` を `state\` にコピー（無くても動きます。
   `switch.lock` と `*.pid` はコピーしない）。
4. ComfyUI guardの `vhotseat-bin.txt` とStrataの `before_load` が
   ポータブルフォルダ内のexeフルパスを指すようにし、`vhotseat doctor` と
   `vhotseat status` で新しいパスが使われているか確認する。
5. 問題なければ旧 `%APPDATA%\vhotseat` と `%LOCALAPPDATA%\vhotseat` は
   削除して構いません（戻す場合はexe隣の `config.yaml` を消すだけです）。

## 注意・未検証事項

Windows対応は**実験的**で、実機Windowsでの検証は限られた環境
（1台のGPU、Strata + ComfyUI portable）でしか行われていません。
特に次は自分の環境で確認してください。

- PDHカウンタによるプロセス別VRAMが実際に値を持つか（`vhotseat status` の
  内訳が0のままなら、解放確認が甘くなります。その場合は
  `gpu.backend: nvidia-smi` でも同じなので、issueとして知らせてください）。
- Strataの `before_load` フックがWindows版Strataで同じ形式か。
- ComfyUI portable環境でguardノードから `vhotseat.exe` が見つかるか
  （見つからなければ `VHOTSEAT_BIN` を設定）。
- 再起動（プロセスツリー終了）がComfyUI/Strataを確実に落とせるか。
  落ちないプロセスがある場合は `process` の文字列をより具体的にしてください。

Windows分岐のモックテストは [`tests/test_windows_port.py`](../tests/test_windows_port.py) にあります。

## ライセンス

MIT。[LICENSE](../LICENSE) を参照。
