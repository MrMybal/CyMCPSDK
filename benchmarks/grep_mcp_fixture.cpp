// Small synthetic grep benchmark. No installation or release artifact depends on it.
#include <algorithm>
#include <cymcp/http.hpp>
#include <cymcp/mcp.hpp>
#include <fstream>
#include <iostream>

using namespace cymcp;
namespace {
void save(const std::filesystem::path& path, const Json& value) {
    std::ofstream out(path, std::ios::binary);
    out << value.dump(2) << '\n';
    if (!out)
        throw Error("ReportWriteFailed", "Cannot write synthetic benchmark report");
}
Json object(Json properties = Json::object(), Json required = Json::array()) {
    return {{"type", "object"},
            {"properties", properties},
            {"required", required},
            {"additionalProperties", false}};
}
Json array(Json item) {
    return {{"type", "array"}, {"items", item}};
}
Json text() {
    return {{"type", "string"}};
}
} // namespace
int main(int argc, char** argv) {
    try {
        if (argc != 3 || std::string(argv[1]) != "--output")
            throw Error("InvalidArguments", "Expected --output DIR");
        const auto output = std::filesystem::u8path(argv[2]);
        std::filesystem::create_directories(output);
        if (std::filesystem::exists(output / "ready.json"))
            throw Error("OutputExists", "Use a fresh benchmark folder");
        std::string logs;
        std::vector<std::string> lines;
        for (int i = 1; i <= 80; ++i) {
            std::string line = "level=INFO event=heartbeat node=worker-" + std::to_string(i % 4) +
                               " seq=" + std::to_string(i) + " status=healthy latency_ms=12";
            if (i == 26)
                line = "request=req-G11 component=checkout node=edge-2 attempt=3";
            if (i == 27)
                line = "level=ERROR code=NET-408 trace=trace-G11";
            if (i == 28)
                line = "cause=DNS_LOOKUP_FAILED retryable=true endpoint=synthetic.invalid";
            if (i == 57)
                line = "request=req-G29 component=checkout node=edge-4 attempt=1";
            if (i == 58)
                line = "level=ERROR code=DB-409 trace=trace-G29";
            if (i == 59)
                line = "cause=LOCK_CONFLICT retryable=false table=synthetic_orders";
            if (i == 12 || i == 68)
                line = "level=INFO event=training_note message=previous ERROR resolved; no current "
                       "failure";
            lines.push_back(line);
            logs += line + '\n';
        }
        Json services = Json::array();
        for (int i = 1; i <= 24; ++i)
            services.push_back({{"description", std::string(120, 'd')},
                                {"id", "service-" + std::to_string(i)},
                                {"node", "worker-" + std::to_string(i % 4)},
                                {"status", i == 7 || i == 19 ? "degraded" : "healthy"}});
        Json snapshot = {{"services", services}};
        auto native = std::make_shared<Registry>(Policy::allow_all());
        std::atomic_int log_calls{0}, service_calls{0};
        native->add(
            {"diagnostics.get_logs",
             "Read the current diagnostic log as multiline text. "
             "An ERROR event's request is on the preceding line and cause on the following line. "
             "INFO notes may mention ERROR without being errors.",
             object(), Json::object(), true, [&](const auto&, const auto&) {
                 ++log_calls;
                 return Json(logs);
             }});
        native->add(
            {"diagnostics.get_services",
             "Read the current service snapshot as JSON. "
             "Each record has description, id, node and status. Status is healthy or degraded.",
             object(),
             {{"type", "object"}},
             true,
             [&](const auto&, const auto&) {
                 ++service_calls;
                 return snapshot;
             }});
        ToolGateway gateway(native);
        McpServerOptions options;
        options.resources = gateway.resources();
        McpServer mcp(*gateway.tools(), "CyMCP small grep benchmark", options);
        Json audit = Json::array();
        std::mutex mutex;
        auto endpoint = [&](const Json& request, const CallContext& context) {
            auto result = mcp.handle(request, context);
            Json event = {{"method", request.value("method", "")},
                          {"request_bytes", request.dump().size()},
                          {"response_bytes", result.is_null() ? 0 : result.dump().size()}};
            if (request.value("method", "") == "tools/call") {
                event["tool"] = request["params"]["name"];
                event["arguments"] = request["params"].value("arguments", Json::object());
            }
            std::lock_guard lock(mutex);
            audit.push_back(std::move(event));
            return result;
        };
        LocalMcpEndpoint advertised;
        advertised.name = "CyMCP small grep benchmark";
        advertised.version = "1";
        advertised.handler = endpoint;
        LocalHttpServer server(LocalHttpServer::UnauthenticatedLoopback{}, endpoint, 2, 1024 * 1024,
                               advertised);
        const auto port = server.start();
        save(output / "dataset.json", {{"log_lines", lines}, {"services", snapshot}});
        // Expected values are independent of grep output and never exposed through MCP.
        save(
            output / "oracle.json",
            {{"tasks",
              Json::array(
                  {{{"kind", "logs"},
                    {"prompt",
                     "Read the current diagnostic logs. Return every actual level=ERROR event "
                     "with its request, code and cause. INFO notes mentioning ERROR are not "
                     "errors. "
                     "Sort by request. Return only JSON {errors:[{request,code,cause}]}."},
                    {"schema", object({{"errors", array(object({{"request", text()},
                                                                {"code", text()},
                                                                {"cause", text()}},
                                                               {"request", "code", "cause"}))}},
                                      {"errors"})},
                    {"expected",
                     {{"errors", Json::array({{{"request", "req-G11"},
                                               {"code", "NET-408"},
                                               {"cause", "DNS_LOOKUP_FAILED"}},
                                              {{"request", "req-G29"},
                                               {"code", "DB-409"},
                                               {"cause", "LOCK_CONFLICT"}}})}}}},
                   {{"kind", "services"},
                    {"prompt",
                     "Read a fresh service snapshot. Return the id and node of every service "
                     "whose status is degraded. Sort by id. Return only JSON "
                     "{services:[{id,node}]}."},
                    {"schema", object({{"services", array(object({{"id", text()}, {"node", text()}},
                                                                 {"id", "node"}))}},
                                      {"services"})},
                    {"expected",
                     {{"services",
                       Json::array({{{"id", "service-19"}, {"node", "worker-3"}},
                                    {{"id", "service-7"}, {"node", "worker-3"}}})}}}}})}});
        save(output / "ready.json",
             {{"endpoint", "http://127.0.0.1:" + std::to_string(port) + "/mcp"},
              {"log_bytes", logs.size()},
              {"json_bytes", snapshot.dump().size()},
              {"public_tools", gateway.tools()->size()}});
        std::string line;
        std::getline(std::cin, line);
        mcp.cancel_all();
        server.stop();
        save(output / "stats.json", {{"log_calls", log_calls.load()},
                                     {"service_calls", service_calls.load()},
                                     {"audit", audit}});
        return 0;
    } catch (const std::exception& e) {
        std::cerr << e.what() << '\n';
        return 1;
    }
}
