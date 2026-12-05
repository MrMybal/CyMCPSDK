// Genuine CyDoc/AI-guide discovery benchmark. Not installed or included in releases.
#include <cymcp/http.hpp>
#include <cymcp/mcp.hpp>
#include <fstream>
#include <iostream>

using namespace cymcp;
namespace {
const std::string ai_uri = "app://docs/ai/DocAI.md";
const std::string manual_uri = "app://docs/manual/Documentation.html#/en/overview";
const std::string manifest_uri = "app://docs/manual/DocData/manifest.json";
Json object(Json properties = Json::object(), Json required = Json::array()) {
    return {{"type", "object"},
            {"properties", properties},
            {"required", required},
            {"additionalProperties", false}};
}
Json text() {
    return {{"type", "string"}};
}
void save(const std::filesystem::path& path, const Json& value) {
    auto temporary = path;
    temporary += ".tmp";
    {
        std::ofstream out(temporary, std::ios::binary);
        out << value.dump(2) << '\n';
        if (!out)
            throw Error("ReportWriteFailed", "Cannot write benchmark report");
    }
    std::filesystem::rename(temporary, path);
}
Resource document(const std::filesystem::path& path, std::string id, std::string uri,
                  std::string mime) {
    Resource resource;
    resource.uri = std::move(uri);
    resource.name = id;
    resource.mime_type = std::move(mime);
    resource.size = static_cast<std::size_t>(std::filesystem::file_size(path));
    // Files are immutable benchmark assets. Only stat metadata is read during startup.
    resource.read = [path, id](std::size_t offset, std::size_t length, const CallContext& context) {
        context.cancellation.check();
        std::ifstream input(path, std::ios::binary);
        input.seekg(static_cast<std::streamoff>(offset));
        std::string data(length, '\0');
        input.read(data.data(), static_cast<std::streamsize>(length));
        if (!input || static_cast<std::size_t>(input.gcount()) != length)
            throw Error("FileError", "Cannot read immutable benchmark document");
        if (context.events)
            context.events(
                {"benchmark.document_read", {{"id", id}, {"offset", offset}, {"bytes", length}}});
        return data;
    };
    return resource;
}
} // namespace
int main(int argc, char** argv) {
    try {
        std::filesystem::path output, documents;
        std::string mode;
        for (int i = 1; i + 1 < argc; i += 2) {
            const std::string option = argv[i];
            if (option == "--output")
                output = std::filesystem::u8path(argv[i + 1]);
            else if (option == "--documents")
                documents = std::filesystem::u8path(argv[i + 1]);
            else if (option == "--mode")
                mode = argv[i + 1];
            else
                throw Error("InvalidArguments", "Unknown benchmark option");
        }
        if (argc != 7 || output.empty() || documents.empty() ||
            (mode != "plain" && mode != "index"))
            throw Error("InvalidArguments",
                        "Expected --mode plain|index --documents DIR --output DIR");
        std::filesystem::create_directories(output);
        for (const auto* name : {"ready.json", "oracle.json", "stats.json", "catalogue.json"})
            if (std::filesystem::exists(output / name))
                throw Error("OutputExists", "Use a fresh benchmark folder");
        auto resources = std::make_shared<ResourceRegistry>(Policy::allow_all());
        resources->add(document(documents / "DocAI.md", "ai", ai_uri, "text/markdown"));
        resources->add(
            document(documents / "Documentation.html", "cydoc-reader", manual_uri, "text/html"));
        resources->add(document(documents / "DocData/manifest.json", "cydoc-manifest", manifest_uri,
                                "application/json"));
        DocumentationLink ai;
        ai.id = "ai-guide";
        ai.title = "Northstar Workshop AI guide";
        ai.uri = ai_uri;
        ai.kind = "ai";
        ai.format = "markdown";
        ai.mime_type = "text/markdown";
        ai.description = "Application-specific guidance for AI agents.";
        ai.language = "en";
        ai.version = "1.0.0";
        auto manual = ai;
        manual.id = "app-manual";
        manual.title = "Northstar Workshop complete manual";
        manual.uri = manual_uri;
        manual.kind = "app";
        manual.format = "cydoc";
        manual.mime_type = "text/html";
        manual.description = "Complete CyDoc manual; machine-readable pages at " + manifest_uri;
        Json links = Json::array();
        for (const auto& link : {ai, manual})
            links.push_back({{"id", link.id},
                             {"title", link.title},
                             {"uri", link.uri},
                             {"kind", link.kind},
                             {"format", link.format},
                             {"mimeType", link.mime_type},
                             {"description", link.description},
                             {"language", link.language},
                             {"version", link.version},
                             {"readable", true}});
        auto native = std::make_shared<Registry>(Policy([](const auto& context, const auto& name,
                                                           const auto& args) {
            if (context.events)
                context.events({"benchmark.native_call", {{"name", name}, {"arguments", args}}});
            return Decision::allow;
        }));
        native->add({"help.documentation",
                     "Locate the application's AI guide and complete CyDoc "
                     "manual. Returns documentation links and machine-readable resource addresses, "
                     "not contents.",
                     object(),
                     {{"type", "object"}},
                     true,
                     [links](const auto&, const auto&) {
                         return Json{{"documentation", links}, {"total_documents", 2}};
                     }});
        auto plan_schema =
            object({{"asset_id", text()},
                    {"agent_profile", text()},
                    {"bundle_format", text()},
                    {"compression_level", {{"type", "integer"}}}},
                   {"asset_id", "agent_profile", "bundle_format", "compression_level"});
        native->add({"exports.prepare_plan",
                     "Prepare a read-only dry-run export plan for an asset. "
                     "Use the agent profile in the AI guide and the offline handoff preset in the "
                     "CyDoc manual. "
                     "No export file is written.",
                     plan_schema,
                     {{"type", "object"}},
                     true,
                     [](const Json& args, const auto&) {
                         if (args.at("asset_id") != "ASSET-7" ||
                             args.at("agent_profile") != "cobalt-review" ||
                             args.at("bundle_format") != "tar-zstd" ||
                             args.at("compression_level") != 7)
                             throw Error("InvalidParameters",
                                         "Plan does not match the documented handoff preset");
                         auto result = args;
                         result["valid"] = true;
                         return result;
                     }});
        native->add({"app.get_status",
                     "Read application status. Does not provide documentation.",
                     object(),
                     {{"type", "object"}},
                     true,
                     [](const auto&, const auto&) { return Json{{"status", "ready"}}; }});
        save(output / "catalogue.json", native->describe());
        save(
            output / "oracle.json",
            {{"tasks",
              Json::array(
                  {{{"kind", "find_and_read"},
                    {"prompt",
                     "Find and read this application's AI guide and complete CyDoc manual. "
                     "For offline handoff packs, report the declared agent profile and retention "
                     "period in days. Also return the AI guide URI and the CyDoc reader entry URI. "
                     "Return only JSON {agent_profile,retention_days,ai_uri,manual_uri}."},
                    {"schema", object({{"agent_profile", text()},
                                       {"retention_days", {{"type", "integer"}}},
                                       {"ai_uri", text()},
                                       {"manual_uri", text()}},
                                      {"agent_profile", "retention_days", "ai_uri", "manual_uri"})},
                    {"expected",
                     {{"agent_profile", "cobalt-review"},
                      {"retention_days", 37},
                      {"ai_uri", ai_uri},
                      {"manual_uri", manual_uri}}}},
                   {{"kind", "apply_documentation"},
                    {"prompt",
                     "Prepare the application's read-only dry-run export plan for ASSET-7 as an "
                     "offline handoff pack. Use the AI guide's profile and the CyDoc export "
                     "preset. "
                     "Use the application's planning function and return only its JSON result, "
                     "with valid, asset_id, agent_profile, bundle_format and compression_level."},
                    {"schema", object({{"valid", {{"type", "boolean"}}},
                                       {"asset_id", text()},
                                       {"agent_profile", text()},
                                       {"bundle_format", text()},
                                       {"compression_level", {{"type", "integer"}}}},
                                      {"valid", "asset_id", "agent_profile", "bundle_format",
                                       "compression_level"})},
                    {"expected",
                     {{"valid", true},
                      {"asset_id", "ASSET-7"},
                      {"agent_profile", "cobalt-review"},
                      {"bundle_format", "tar-zstd"},
                      {"compression_level", 7}}}}})}});
        ToolGatewayOptions options;
        if (mode == "index")
            options.documentation = {ai, manual};
        ToolGateway gateway(native, options, resources);
        const auto bootstrap = gateway.tools()->describe().dump();
        if (bootstrap.find(ai_uri) != std::string::npos ||
            bootstrap.find(manual_uri) != std::string::npos ||
            bootstrap.find("cobalt-review") != std::string::npos ||
            bootstrap.find("tar-zstd") != std::string::npos)
            throw Error("BootstrapLeak", "Document addresses or facts leaked into startup schemas");
        McpServerOptions mcp_options;
        mcp_options.resources = resources;
        McpServer mcp(*gateway.tools(), "CyMCP documentation benchmark", mcp_options);
        Json audit = Json::array();
        std::mutex mutex;
        auto endpoint = [&](const Json& request, const CallContext& context) {
            Json events = Json::array();
            auto measured = context;
            measured.events = [&](const Event& event) {
                if (event.type.starts_with("benchmark."))
                    events.push_back({{"type", event.type}, {"data", event.data}});
            };
            auto reply = mcp.handle(request, measured);
            Json event = {{"method", request.value("method", "")}, {"events", events}};
            if (request.value("method", "") == "tools/call") {
                event["tool"] = request["params"]["name"];
                event["arguments"] = request["params"].value("arguments", Json::object());
                event["turn"] =
                    request["params"].value("_meta", Json::object()).value("benchmark/turn", 0);
                event["success"] = !reply.contains("error") &&
                                   !reply.value("result", Json::object()).value("isError", false);
                const auto encoded = reply.dump();
                event["ai_fact_delivered"] = encoded.find("cobalt-review") != std::string::npos;
                event["manual_policy_delivered"] = encoded.find("37") != std::string::npos &&
                                                   encoded.find("retention") != std::string::npos;
                event["manual_preset_delivered"] = encoded.find("tar-zstd") != std::string::npos;
            }
            std::lock_guard lock(mutex);
            audit.push_back(std::move(event));
            return reply;
        };
        LocalMcpEndpoint advertised;
        advertised.name = "CyMCP documentation benchmark";
        advertised.version = "1";
        advertised.handler = endpoint;
        LocalHttpServer server(LocalHttpServer::UnauthenticatedLoopback{}, endpoint, 2, 1024 * 1024,
                               advertised);
        const auto port = server.start();
        save(output / "ready.json",
             {{"endpoint", "http://127.0.0.1:" + std::to_string(port) + "/mcp"},
              {"mode", mode},
              {"native_tools", native->size()},
              {"public_tools", gateway.tools()->size()},
              {"bootstrap_links_or_facts", false}});
        std::string stop;
        std::getline(std::cin, stop);
        mcp.cancel_all();
        server.stop();
        save(output / "stats.json", {{"audit", audit}});
        return 0;
    } catch (const std::exception& e) {
        std::cerr << e.what() << '\n';
        return 1;
    }
}
