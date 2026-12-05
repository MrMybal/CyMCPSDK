---
id: integration
title: Integrate the C++ library
description: Link only the modules your host needs and keep provider work outside its UI thread.
section: Develop with the SDK
order: 20
revision: 7
previous:
next: operations#registry
---

## Build requirements {#build}

**Goal:** link the SDK, register a permitted operation, then connect a provider on a worker.
Follow the next pages for [operations](doc:operations#registry) and [permissions](doc:permissions#policy).

Use CMake 3.24+, C++20 and system threads. Windows uses Visual Studio 2022 C++, Windows SDK,
and BCrypt. Linux/macOS use POSIX APIs. HTTP(S) uses libcurl on all three platforms.
Install libcurl development files with a TLS backend and set `CURL_ROOT` or
`CMAKE_PREFIX_PATH` for a custom installation. Windows Chat Lab's build script accepts
`-CurlRoot PATH`. Installed SDK consumers also need `CURL::libcurl`.
Current cross-platform distribution limits are listed in the source version notes.

The optional Linux windowed Chat Lab needs SDL3 3.4+ development files and the full CyUI
checkout, including its portable example host. From a graphical session, run
`bash tools/build-chat-linux.sh ../CyUI`. Set `CMAKE_PREFIX_PATH` for a custom SDL3 installation.
The script builds, tests and prepares a local application archive. SDL3 is confined to the example;
the `CyMCP::ChatUI` library continues to use the host application's rendering backend.

The validated Android scope is Core and optional embedded Code Mode with an NDK build.
Disable HTTP, Platform, MCP, AI, Local and examples for that minimal host. Full Android
application and native CLI integration remain host-specific work.

```sh
cmake -S . -B build -DCMAKE_BUILD_TYPE=Release
cmake --build build --config Release --parallel 4
cmake --install build --config Release --prefix install
```

**Expected result:** `install/include/cymcp/` contains the public headers and the install tree
contains the exported CMake package. Point your host's `CMAKE_PREFIX_PATH` to that prefix.
If configuration cannot find `CURL::libcurl`, install libcurl development files with TLS and
set `CURL_ROOT` before configuring again.

An installed host uses the exported targets:

```cmake
find_package(CyMCPSDK 0.8 CONFIG REQUIRED)
target_link_libraries(my_app PRIVATE CyMCP::Core CyMCP::MCP CyMCP::AI)
```

Alternatively use `add_subdirectory(external/CyMCPSDK)`. Disable unneeded modules with
`CYMCP_BUILD_HTTP`, `CYMCP_BUILD_PLATFORM`, `CYMCP_BUILD_MCP`, `CYMCP_BUILD_AI` and
`CYMCP_BUILD_LOCAL`; CMake checks dependencies. `core-only` builds the operation core.
`CYMCP_BUILD_CODE_MODE=ON` adds the embedded orchestration target; see
[Code Mode](doc:optimization#code-mode).

## Trace the SDK and application {#tracing}

Enable `CYMCP_ENABLE_INSIGHT=ON`, or use the `insight` CMake preset, to instrument
the SDK and examples with the shared CyInsightLib 0.1.1 runtime. Tracing is off
by default; disabled builds need no profiling runtime or network download.
The Windows build script accepts `-Insight`. The published Windows example
includes the profiling DLL and its MIT notice.

Set a writable UTF-8 output path before launching an instrumented example:

```powershell
$env:CYMCP_TRACE_FILE = "$PWD/chat-lab.cytrace"
./cymcp_chat_app.exe
Remove-Item Env:CYMCP_TRACE_FILE
```

Close Chat Lab normally to finalize the capture, then open the `.cytrace` in
CyInsights. Captures contain static scope names and source locations, numeric
metrics, worker activity and Chat Lab frames; SDK instrumentation omits prompts,
credentials, operation arguments and results. A capture failure does not stop
the application's work. Without `CYMCP_TRACE_FILE`, examples open no capture.

For your own application, link `CyMCP::Insight` with your selected SDK modules.
Use `<cymcp/insight.hpp>` and `CYMCP_INSIGHT_SCOPE("Application/Work")` in its code.
The application owns one `cyi::Session`; its libraries only emit instrumentation.
Close measured scopes and join producers before stopping the session. Rebuild
all components with compatible headers and the same shared runtime.

Use `FETCHCONTENT_SOURCE_DIR_CYINSIGHTLIB` for explicit local sources, or provide
a shared CyInsightLib 0.1.1 package through `CMAKE_PREFIX_PATH`. The source guide
`Docs/Debugging.md` describes offline builds, capture lifetime and host integration.

## Create a conversation {#providers}

```cpp
#include <cymcp/ai.hpp>

cymcp::ProviderRegistry providers;
cymcp::ProviderConfig config;
config.settings["base_url"] = "http://127.0.0.1:11434";
auto provider = providers.create("ollama", config);
```

Construct `Conversation(provider, model_id)` with a real installed model ID, then call
`connect()` and `send(text_block(prompt))`. These synchronous calls belong on a worker.
`send_async(executor, content, context)` returns a future; keep the executor/provider alive.
`CallContext.events` receives deltas and activity. Transfer them through an `EventQueue`
to the UI. `cancel()` requests cancellation; `reconnect()` is explicit.

**Expected result:** connection events arrive on the worker; a deliberately sent prompt produces
text deltas and a completion event. First verify the provider's model catalogue and authentication.
The sample creates a provider only; it needs a running Ollama service and an installed model
before a conversation can respond. See [connection troubleshooting](doc:troubleshooting#connection).

## Embed the CyUI panel {#chat-ui}

`CYMCP_BUILD_CHAT_UI` and `CYMCP_BUILD_CHAT_APP` are off by default. The host supplies
`CyUI::DocumentViews`, or sets `CYMCP_CYUI_SOURCE_DIR` to a compatible CyUI checkout.
An installed consumer creates its CyUI target before requesting `COMPONENTS ChatUI`.
Use CyUI `14e1c6f` or later for the transcript selection and wrapping fixes.
Build the SDK and the host with the same CyUI revision.

```cpp
#include <cymcp/chat_ui.hpp>

// After the host has created its ImGui context and initialized CyUI:
cymcp::ChatController controller;
cymcp::ChatPanel panel(controller);

// Inside the host window, between NewFrame and Render:
panel.draw();
```

`ChatController::open(ChatConnection)` schedules the connection. `send`, `refresh_models`,
`save`, `disconnect` and `reconnect` also schedule worker operations; `poll` transfers results.
Use the controller and its state from one host UI thread. Destroy it before the ImGui context
and provider modules. Its destructor cancels and joins the worker.

`ChatPanelOptions` supplies file selection, link opening and cached document resources.
Without a link callback, the panel offers a link to copy. Set the host's initial CyUI locale
to `en` for English; the Windows example does so by default.
