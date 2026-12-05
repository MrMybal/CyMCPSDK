// Synthetic discovery benchmark only; never installed or packaged for release.
#include <array>
#include <cymcp/http.hpp>
#include <cymcp/mcp.hpp>
#include <fstream>
#include <iostream>

using namespace cymcp;
namespace {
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
            throw Error("ReportWriteFailed", "Cannot write synthetic benchmark report");
    }
    std::filesystem::rename(temporary, path);
}
} // namespace
int main(int argc, char** argv) {
    try {
        if (argc != 3 || std::string(argv[1]) != "--output")
            throw Error("InvalidArguments", "Expected --output DIR");
        const auto output = std::filesystem::u8path(argv[2]);
        std::filesystem::create_directories(output);
        for (const auto* name : {"ready.json", "oracle.json", "stats.json", "catalogue.json"})
            if (std::filesystem::exists(output / name))
                throw Error("OutputExists", "Use a fresh benchmark folder");
        Json native_calls = Json::array(), audit = Json::array();
        std::mutex mutex;
        auto native =
            std::make_shared<Registry>(Policy([&](const auto&, const auto& name, const auto& args) {
                std::lock_guard lock(mutex);
                native_calls.push_back({{"name", name}, {"arguments", args}});
                return Decision::allow;
            }));
        constexpr std::array<const char*, 12> domains{
            "devices", "shipping", "billing", "auth",          "cache",  "database",
            "files",   "jobs",     "metrics", "notifications", "render", "sessions"};
        constexpr std::array<const char*, 20> actions{
            "get_connection", "get_progress",      "get_balance",    "get_status",
            "get_statistics", "get_configuration", "list_items",     "get_health",
            "get_schema",     "get_version",       "list_labels",    "get_help",
            "get_theme",      "get_layout",        "get_limits",     "list_regions",
            "get_format",     "get_defaults",      "list_templates", "get_capabilities"};
        for (const auto* domain : domains) {
            for (const auto* action : actions) {
                const auto name = std::string(domain) + "." + action;
                if (name == "devices.get_connection") {
                    native->add(
                        {name,
                         "Read live connectivity for a registered physical device, "
                         "including a printer. Returns connected and transport. Requires "
                         "device_id.",
                         object({{"device_id", text()}}, {"device_id"}),
                         {{"type", "object"}},
                         true,
                         [](const Json& args, const auto&) {
                             if (args.at("device_id") != "MX-4")
                                 throw Error("InvalidParameters", "Unknown synthetic device");
                             return Json{
                                 {"device_id", "MX-4"}, {"connected", true}, {"transport", "usb"}};
                         }});
                } else if (name == "shipping.get_progress") {
                    native->add(
                        {name,
                         "Read live delivery tracking for a parcel shipment. Returns "
                         "stage and invoice_id for its associated invoice. Requires shipment_id.",
                         object({{"shipment_id", text()}}, {"shipment_id"}),
                         {{"type", "object"}},
                         true,
                         [](const Json& args, const auto&) {
                             if (args.at("shipment_id") != "SH-203")
                                 throw Error("InvalidParameters", "Unknown synthetic shipment");
                             return Json{{"shipment_id", "SH-203"},
                                         {"stage", "in_transit"},
                                         {"invoice_id", "INV-83"}};
                         }});
                } else if (name == "billing.get_balance") {
                    native->add({name,
                                 "Read the current outstanding amount of a customer invoice. "
                                 "Returns balance_cents and currency. Requires invoice_id.",
                                 object({{"invoice_id", text()}}, {"invoice_id"}),
                                 {{"type", "object"}},
                                 true,
                                 [](const Json& args, const auto&) {
                                     if (args.at("invoice_id") != "INV-83")
                                         throw Error("InvalidParameters",
                                                     "Unknown synthetic invoice");
                                     return Json{{"invoice_id", "INV-83"},
                                                 {"balance_cents", 1875},
                                                 {"currency", "EUR"}};
                                 }});
                } else {
                    native->add({name,
                                 "Read " + std::string(action) + " reference metadata for the " +
                                     domain +
                                     " feature. Static UI preferences and display conventions "
                                     "for this domain; returns reference_name and revision.",
                                 object(),
                                 {{"type", "object"}},
                                 true,
                                 [name](const auto&, const auto&) {
                                     return Json{{"reference_name", name}, {"revision", 1}};
                                 }});
                }
            }
        }
        save(output / "catalogue.json", native->describe());
        save(
            output / "oracle.json",
            {{"tasks",
              Json::array(
                  {{{"kind", "precise"},
                    {"prompt",
                     "Check whether the registered printer MX-4 is currently connected and "
                     "which transport it uses. Return only JSON {connected,transport}."},
                    {"schema", object({{"connected", {{"type", "boolean"}}}, {"transport", text()}},
                                      {"connected", "transport"})},
                    {"expected", {{"connected", true}, {"transport", "usb"}}},
                    {"required_calls", Json::array({{{"name", "devices.get_connection"},
                                                     {"arguments", {{"device_id", "MX-4"}}}}})}},
                   {{"kind", "chained"},
                    {"prompt",
                     "For parcel SH-203, retrieve its current delivery stage and the outstanding "
                     "amount of its associated invoice. Obtain that invoice identifier from the "
                     "shipment data. Return only JSON {stage,balance_cents,currency}."},
                    {"schema", object({{"stage", text()},
                                       {"balance_cents", {{"type", "integer"}}},
                                       {"currency", text()}},
                                      {"stage", "balance_cents", "currency"})},
                    {"expected",
                     {{"stage", "in_transit"}, {"balance_cents", 1875}, {"currency", "EUR"}}},
                    {"required_calls",
                     Json::array({{{"name", "shipping.get_progress"},
                                   {"arguments", {{"shipment_id", "SH-203"}}}},
                                  {{"name", "billing.get_balance"},
                                   {"arguments", {{"invoice_id", "INV-83"}}}}})}}})}});
        ToolGateway gateway(native);
        McpServerOptions options;
        options.resources = gateway.resources();
        McpServer mcp(*gateway.tools(), "CyMCP category discovery benchmark", options);
        auto endpoint = [&](const Json& request, const CallContext& context) {
            auto result = mcp.handle(request, context);
            Json event = {{"method", request.value("method", "")},
                          {"request_bytes", request.dump().size()},
                          {"response_bytes", result.is_null() ? 0 : result.dump().size()}};
            if (request.value("method", "") == "tools/call") {
                event["tool"] = request["params"]["name"];
                event["arguments"] = request["params"].value("arguments", Json::object());
                event["turn"] =
                    request["params"].value("_meta", Json::object()).value("benchmark/turn", 0);
                event["success"] = !result.contains("error") &&
                                   !result.value("result", Json::object()).value("isError", false);
                if (event["tool"] == "cy_tools_search" && event["success"].get<bool>()) {
                    const auto content =
                        result["result"].value("structuredContent", Json::object());
                    event["returned_tools"] = Json::array();
                    for (const auto& item : content.value("tools", Json::array()))
                        event["returned_tools"].push_back(item["name"]);
                    event["returned_categories"] = content.value("categories", Json::array());
                }
            }
            std::lock_guard lock(mutex);
            audit.push_back(std::move(event));
            return result;
        };
        LocalMcpEndpoint advertised;
        advertised.name = "CyMCP category discovery benchmark";
        advertised.version = "1";
        advertised.handler = endpoint;
        LocalHttpServer server(LocalHttpServer::UnauthenticatedLoopback{}, endpoint, 2, 1024 * 1024,
                               advertised);
        const auto port = server.start();
        save(output / "ready.json",
             {{"endpoint", "http://127.0.0.1:" + std::to_string(port) + "/mcp"},
              {"native_tools", native->size()},
              {"categories", domains.size()},
              {"functions_per_category", actions.size()},
              {"public_tools", gateway.tools()->size()}});
        std::string line;
        std::getline(std::cin, line);
        mcp.cancel_all();
        server.stop();
        save(output / "stats.json", {{"native_calls", native_calls}, {"audit", audit}});
        return 0;
    } catch (const std::exception& e) {
        std::cerr << e.what() << '\n';
        return 1;
    }
}
