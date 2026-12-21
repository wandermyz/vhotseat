# vhotseat Windows版

[wandermyz/vhotseat](https://github.com/wandermyz/vhotseat)（MITライセンス）のWindows移植です。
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

このフォルダで:

```powershell
py -m pip install .
vhotseat --help
```

`vhotseat` コマンドが見つからない場合は、Pythonの `Scripts` フォルダがPATHに入っていないので、
`py -m pip install --user .` の出力先を確認するか、フルパスで実行してください。
ComfyUIのguardノードは `vhotseat` をPATHから探します。見つからない環境では
環境変数 `VHOTSEAT_BIN` に `vhotseat.exe` のフルパスを設定してください。

## 設定

1. `config.example.windows.yaml` を `%APPDATA%\vhotseat\config.yaml` にコピーする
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

4. ComfyUIのguardノードを入れる: `integrations\comfyui\vhotseat_guard` フォルダを
   ComfyUIの `custom_nodes` の中にコピーして、ComfyUIを再起動する。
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
  えんぴつv2 Q4のロード前後の空きRAMの減り具合を見て調整してください。
- **ロック**: `msvcrt.locking` によるバイト範囲ロックです。保持者のメモは
  ロックファイルの隣の `.holder` ファイルに書きます（Windowsではロック中の
  バイトが他プロセスから読めないため）。
- **パス**: 設定は `%APPDATA%\vhotseat\config.yaml`、状態（ロック・イベント・
  テレメトリ）は `%LOCALAPPDATA%\vhotseat\` です。`VHOTSEAT_CONFIG` と
  `XDG_CONFIG_HOME` / `XDG_STATE_HOME` での上書きも効きます。

## 注意・未検証事項

この移植はLinux上で開発・テストされており、**実機Windowsでの検証はまだです**。
特に次は実機で確認してください。

- PDHカウンタによるプロセス別VRAMが実際に値を持つか（`vhotseat status` の
  内訳が0のままなら、解放確認が甘くなります。その場合は
  `gpu.backend: nvidia-smi` でも同じなので、issueとして知らせてください）。
- Strataの `before_load` フックがWindows版Strataで同じ形式か。
- ComfyUI portable環境でguardノードから `vhotseat.exe` が見つかるか
  （見つからなければ `VHOTSEAT_BIN` を設定）。
- 再起動（プロセスツリー終了）がComfyUI/Strataを確実に落とせるか。
  落ちないプロセスがある場合は `process` の文字列をより具体的にしてください。

Linux版のテストスイートは移植後も同じ結果です（151 passed / 3 failed。
3件は移植前からこの開発環境で失敗するもので、回帰ではありません）。
Windows分岐のモックテストは `tests/test_windows_port.py` にあります。

## ライセンス

MIT（upstreamの `LICENSE` をそのまま同梱）。原作者: wandermyz。
