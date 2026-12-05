// Synthetic, loopback-only fixture for external fresh-agent benchmarks.
// It is deliberately absent from installation and release targets. The parent owns
// stdin and the report directory; neither reports nor the oracle are MCP resources.
#include <cymcp/code_mode.hpp>
#include <cymcp/http.hpp>
#include <cymcp/mcp.hpp>
#include <cymcp/performance.hpp>
#include <algorithm>
#include <array>
#include <charconv>
#include <cstdint>
#include <fstream>
#include <iomanip>
#include <iostream>
#include <set>
#include <sstream>
#include <utility>

namespace {
using namespace cymcp;
constexpr std::array<const char*, 4> categories{"books", "electronics", "home", "outdoors"};
constexpr std::array<int, 4> discounts{500, 1250, 2000, 750};
constexpr std::array<int, 4> minimum_stocks{2, 7, 5, 11};
constexpr int item_count = 240;

struct FixtureOptions {
    std::size_t tools = 63, page_size = 64;
    bool sequence = false;
};

std::string numbered(const std::string& prefix, std::size_t value, int width = 4) {
    std::ostringstream result;
    result << prefix << std::setfill('0') << std::setw(width) << value;
    return result.str();
}

std::uint32_t request_seed(const std::string& request_id) {
    std::uint32_t result = 2166136261U;
    for (unsigned char byte : request_id) {
        result ^= byte;
        result *= 16777619U;
    }
    return result;
}

struct Rule { int discount_bps, minimum_stock; };

std::array<Rule, 4> request_rules(const std::string& request_id = {}) {
    std::array<Rule, 4> result{};
    const auto seed = request_seed(request_id);
    for (std::size_t c = 0; c < result.size(); ++c)
        result[c] = {discounts[c] + (request_id.empty() ? 0 :
                                        static_cast<int>((seed >> (c * 5)) % 11) * 25),
                     minimum_stocks[c] + (request_id.empty() ? 0 :
                                        static_cast<int>((seed >> (c * 4)) % 4))};
    return result;
}

std::string item_id(int n) {
    std::ostringstream result;
    result << "sku-" << std::setfill('0') << std::setw(4) << n;
    return result.str();
}

struct Item {
    std::string id, name, category, details;
    bool enabled;
    int stock, price_cents;
};

std::vector<Item> make_items(const std::string& request_id = {}) {
    std::vector<Item> result;
    result.reserve(item_count);
    const auto seed = request_seed(request_id);
    const auto enable_offset = request_id.empty() ? 0 : static_cast<int>(seed % 31);
    const auto stock_offset = request_id.empty() ? 0 : static_cast<int>(seed % 47);
    const auto zero_offset = request_id.empty() ? 0 : static_cast<int>(seed % 13);
    const auto price_offset = request_id.empty() ? 0 : static_cast<int>(seed % 25000);
    for (int n = 1; n <= item_count; ++n) {
        const auto category = categories[static_cast<std::size_t>((n - 1) % 4)];
        const auto id = item_id(n);
        std::string details = "Synthetic description for " + id + " in " + category +
                              ". This deterministic product note describes packaging, materials, "
                              "display guidance, color variations, care instructions and sample "
                              "warehouse context. It contains no customer or production data. ";
        const auto seed = details;
        while (details.size() < 512)
            details += seed;
        details.resize(512);
        result.push_back({id, "Sample " + std::string(category) + " product " + std::to_string(n),
                          category, std::move(details), (n + enable_offset) % 7 != 0 &&
                              (n + enable_offset) % 11 != 0,
                          (n + zero_offset) % 13 == 0 ? 0 : (n * 11 + stock_offset) % 47,
                          200 + (n * 7919 + price_offset) % 25000});
    }
    return result;
}

Json inventory_json(const std::vector<Item>& items, const std::string& request_id = {}) {
    Json result = Json::array();
    for (const auto& item : items)
        result.push_back({{"id", item.id}, {"name", item.name}, {"category", item.category},
                          {"enabled", item.enabled}, {"stock", item.stock},
                          {"price_cents", item.price_cents}, {"details", item.details}});
    Json snapshot = {{"items", std::move(result)}};
    if (!request_id.empty())
        snapshot["request_id"] = request_id;
    return snapshot;
}

Json object_schema(Json properties, Json required = Json::array()) {
    return {{"type", "object"}, {"properties", std::move(properties)},
            {"required", std::move(required)}, {"additionalProperties", false}};
}

Json request_id_schema() { return {{"type", "string"}, {"minLength", 1}, {"maxLength", 96}}; }

Json sequence_oracle() {
    Json turns = Json::array();
    for (int turn = 1; turn <= 40; ++turn) {
        const auto request_id = numbered("request-", static_cast<std::size_t>(turn), 3);
        const auto snapshot = make_items(request_id);
        const auto rules = request_rules(request_id);
        const int min_stock = 1 + ((turn - 1) * 7) % 29;
        const int category_mask = 1 + ((turn - 1) * 7) % 15;
        const bool complex = turn % 2 == 0;
        Json selected_categories = Json::array();
        std::string category_text;
        for (std::size_t c = 0; c < categories.size(); ++c) {
            if (!(category_mask & (1 << c)))
                continue;
            selected_categories.push_back(categories[c]);
            if (!category_text.empty())
                category_text += ", ";
            category_text += categories[c];
        }
        int count = 0;
        std::int64_t stock_total = 0;
        std::vector<std::pair<std::int64_t, std::string>> ranked;
        // Independent expected-answer calculation over typed C++ records. No
        // Registry invocation, JavaScript execution or gateway result is consulted.
        for (const auto& item : snapshot) {
            for (std::size_t c = 0; c < categories.size(); ++c) {
                if (!(category_mask & (1 << c)) || item.category != categories[c] ||
                    !item.enabled || item.stock < min_stock)
                    continue;
                ++count;
                stock_total += item.stock;
                if (item.stock >= rules[c].minimum_stock)
                    ranked.emplace_back(static_cast<std::int64_t>(item.price_cents) *
                                            (10000 - rules[c].discount_bps) / 10000,
                                        item.id);
            }
        }
        std::sort(ranked.begin(), ranked.end());
        Json expected = {{"request_id", request_id}};
        Json output_properties = {{"request_id", request_id_schema()}};
        output_properties["request_id"]["const"] = request_id;
        Json required = {"request_id"};
        std::string prompt = "Request " + request_id + ". ";
        prompt += turn % 4 < 2 ? "Fetch the current inventory snapshot for this request_id. " :
                                "Read a fresh inventory snapshot using this request_id. ";
        prompt += "Snapshot values and pricing rules change with request_id; never reuse an "
                  "earlier request's data. Consider only enabled=true items in categories [" +
                  category_text + "] with stock>=" + std::to_string(min_stock) + ". ";
        if (complex) {
            Json ids = Json::array();
            std::int64_t total = 0;
            for (std::size_t n = 0; n < 5; ++n) {
                ids.push_back(ranked.at(n).second);
                total += ranked.at(n).first;
            }
            expected["item_ids"] = ids;
            expected["total_cents"] = total;
            output_properties["item_ids"] = {{"type", "array"},
                                               {"items", {{"type", "string"}}},
                                               {"minItems", 5}, {"maxItems", 5},
                                               {"uniqueItems", true}};
            output_properties["total_cents"] = {{"type", "integer"}, {"minimum", 0}};
            required.push_back("item_ids");
            required.push_back("total_cents");
            prompt += "Retrieve pricing.get_rule for all four categories (books, electronics, "
                      "home, outdoors), passing this request_id to every call, even for excluded "
                      "categories. Eligible items must also meet their category minimum_stock. "
                      "Compute discounted_price_cents=floor(price_cents*(10000-discount_bps)/10000) "
                      "using integer arithmetic. Sort ascending by discounted_price_cents, then "
                      "lexicographic id. Select exactly the first five (one unit per item) and sum "
                      "their discounted prices. Call cart.set_selection exactly once for this "
                      "request_id with the ordered item_ids and total_cents. Return only JSON "
                      "with request_id, item_ids and total_cents matching the saved selection.";
        } else {
            expected["enabled_in_stock_count"] = count;
            expected["total_stock"] = stock_total;
            output_properties["enabled_in_stock_count"] = {{"type", "integer"}, {"minimum", 0}};
            output_properties["total_stock"] = {{"type", "integer"}, {"minimum", 0}};
            required.push_back("enabled_in_stock_count");
            required.push_back("total_stock");
            prompt += "Compute the number of these items and the sum of their stock values. "
                      "Do not mutate anything. Return only JSON with request_id, "
                      "enabled_in_stock_count and total_stock.";
        }
        turns.push_back({{"turn", turn}, {"request_id", request_id},
                         {"kind", complex ? "complex" : "simple"},
                         {"criteria", {{"min_stock", min_stock},
                                       {"categories", selected_categories}, {"n_select", 5}}},
                         {"prompt", prompt}, {"expected", expected},
                         {"output_schema", object_schema(output_properties, required)},
                         {"expected_mutations", complex ? 1 : 0},
                         {"minimum_native_calls", complex ? 6 : 1},
                         {"required_native_calls", complex ?
                             Json{{"inventory.list_items", 1}, {"pricing.get_rule", 4},
                                  {"cart.set_selection", 1}} : Json{{"inventory.list_items", 1}}},
                         {"parent_only_source", {{"seed_fnv1a32", request_seed(request_id)},
                                                  {"snapshot_sha256", sha256(inventory_json(
                                                                           snapshot, request_id).dump())},
                                                  {"eligible_complex_count", ranked.size()}}}});
    }
    return turns;
}

// The oracle works on the typed source, independently of the JSON tool handlers
// and all gateway/interpreter paths. It is never registered as an operation.
Json make_oracle(const std::vector<Item>& items, const FixtureOptions& options) {
    int eligible_count = 0;
    std::int64_t total_stock = 0;
    std::vector<std::pair<std::int64_t, std::string>> ranked;
    Json source_rules = Json::object();
    for (std::size_t c = 0; c < categories.size(); ++c)
        source_rules[categories[c]] = {{"discount_bps", discounts[c]},
                                       {"minimum_stock", minimum_stocks[c]}};
    for (const auto& item : items) {
        if (item.enabled && item.stock > 0) {
            ++eligible_count;
            total_stock += item.stock;
        }
        for (std::size_t c = 0; c < categories.size(); ++c) {
            if (item.category == categories[c] && item.enabled &&
                item.stock >= minimum_stocks[c]) {
                const auto price = static_cast<std::int64_t>(item.price_cents) *
                                   (10000 - discounts[c]) / 10000;
                ranked.emplace_back(price, item.id);
            }
        }
    }
    std::sort(ranked.begin(), ranked.end());
    Json ids = Json::array(), ranked_details = Json::array();
    std::int64_t total_cents = 0;
    for (std::size_t i = 0; i < 5; ++i) {
        ids.push_back(ranked.at(i).second);
        total_cents += ranked.at(i).first;
        ranked_details.push_back({{"id", ranked.at(i).second},
                                  {"discounted_price_cents", ranked.at(i).first}});
    }
    const std::string simple_prompt =
        "Use the connected synthetic inventory service. Among items with enabled=true and "
        "stock>0, compute the number of items and the sum of their stock values. Do not mutate "
        "anything. Return only JSON with keys enabled_in_stock_count and total_stock.";
    const std::string complex_prompt =
        "Use the connected synthetic inventory, pricing and cart service. Retrieve all inventory "
        "items and the pricing rule for each category: books, electronics, home, outdoors. "
        "An item is eligible when enabled=true and stock>=its category minimum_stock. For each "
        "eligible item compute discounted_price_cents=floor(price_cents*(10000-discount_bps)/10000) "
        "using integer arithmetic. Sort ascending by discounted_price_cents, then by id in "
        "lexicographic order. Select the first five items in this order and sum their discounted "
        "prices (one unit per item). Call cart.set_selection exactly once with item_ids in that "
        "order and total_cents equal to that sum. Return only JSON with keys item_ids and "
        "total_cents matching the saved selection.";
    Json result = {{"schema_version", 1},
            {"dataset", {{"id", "cymcp-agent-synthetic-v1"}, {"item_count", items.size()},
                          {"details_bytes_per_item", 512}, {"native_tool_count", options.tools},
                          {"inventory_sha256", sha256(inventory_json(items).dump())}}},
            {"tasks", {{"simple", {{"prompt", simple_prompt},
                                     {"expected", {{"enabled_in_stock_count", eligible_count},
                                                   {"total_stock", total_stock}}}}},
                       {"complex", {{"prompt", complex_prompt},
                                      {"expected", {{"item_ids", ids},
                                                    {"total_cents", total_cents}}}}}}},
            {"parent_only_source", {{"rules", source_rules},
                                     {"selected_price_details", ranked_details},
                                     {"eligible_complex_count", ranked.size()},
                                     {"generation", "n=1..240; category=(n-1)%4; enabled="
                                                    "n%7!=0&&n%11!=0; stock=n%13==0?0:(n*11)%47; "
                                                    "price_cents=200+(n*7919)%25000"}}}};
    result["sequence_enabled"] = options.sequence;
    if (options.sequence) {
        result["sequence"] = sequence_oracle();
        result["tasks"]["simple"] = result["sequence"][0];
        result["tasks"]["complex"] = result["sequence"][1];
        result["parent_only_source"]["sequence_generation"] =
            "seed=FNV-1a32(request_id UTF-8); enabled offsets seed%31; stock offset seed%47; "
            "zero-stock offset seed%13; price offset seed%25000; discount increment "
            "((seed>>(category_index*5))%11)*25; minimum_stock increment "
            "(seed>>(category_index*4))%4. Every request has its own snapshot and rules.";
    }
    return result;
}

struct SelectionRecord {
    std::uint64_t attempts = 0, mutations = 0;
    Json item_ids = Json::array();
    std::int64_t total_cents = 0;
};

struct Selection : SelectionRecord {
    std::mutex mutex;
    std::map<std::string, SelectionRecord> by_request_id;
};

std::string observable_request_id(const Json& args) {
    if (args.is_object() && args.contains("request_id") && args["request_id"].is_string())
        return args["request_id"].get<std::string>();
    return {};
}

void register_tools(Registry& registry, const std::vector<Item>& items, Selection& selection,
                    const FixtureOptions& options) {
    const auto inventory = std::make_shared<const Json>(inventory_json(items));
    auto inventory_input = object_schema(Json::object());
    if (options.sequence)
        inventory_input = object_schema({{"request_id", request_id_schema()}}, {"request_id"});
    registry.add({"inventory.list_items",
                  std::string("Return all 240 synthetic inventory items with id, name, category, enabled, ") +
                  "stock, price_cents and descriptive details. " +
                      (options.sequence ? "No filtering. " : "No arguments or filtering. ") +
                  "Use stock and enabled for availability; prices are integer cents." +
                      std::string(options.sequence ?
                          " In sequence mode request_id is required and selects a changing "
                          "snapshot. Always fetch the snapshot for the current request_id." : ""),
                  inventory_input, {{"type", "object"}}, true,
                  [inventory, sequence = options.sequence](const Json& args, const CallContext&) {
                      if (!sequence)
                          return *inventory;
                      const auto request_id = args.at("request_id").get<std::string>();
                      return inventory_json(make_items(request_id), request_id);
                  }});
    auto pricing_input = object_schema(
        {{"category", {{"type", "string"}, {"enum", categories}}}}, {"category"});
    if (options.sequence) {
        pricing_input["properties"]["request_id"] = request_id_schema();
        pricing_input["required"].push_back("request_id");
    }
    registry.add({"pricing.get_rule",
                  "Return discount_bps and minimum_stock for one category: books, electronics, "
                  "home, outdoors. The discounted unit price in cents is "
                  "floor(price_cents*(10000-discount_bps)/10000), using integer arithmetic." +
                      std::string(options.sequence ? " request_id is required; rules vary by "
                                                     "request_id and must be fetched anew." : ""),
                  pricing_input,
                  {{"type", "object"}}, true,
                  [sequence = options.sequence](const Json& args, const CallContext&) {
                      const auto category = args.at("category").get<std::string>();
                      const auto request_id = sequence ? args.at("request_id").get<std::string>() :
                                                         std::string();
                      const auto rules = request_rules(request_id);
                      for (std::size_t c = 0; c < categories.size(); ++c) {
                          if (category == categories[c]) {
                              Json result = {{"category", category},
                                             {"discount_bps", rules[c].discount_bps},
                                             {"minimum_stock", rules[c].minimum_stock}};
                              if (sequence)
                                  result["request_id"] = request_id;
                              return result;
                          }
                      }
                      throw Error("InvalidParameters", "Unknown synthetic category");
                  }});
    auto cart_input = object_schema(
        {{"item_ids", {{"type", "array"}, {"items", {{"type", "string"}}},
                        {"minItems", 5}, {"maxItems", 5}, {"uniqueItems", true}}},
         {"total_cents", {{"type", "integer"}, {"minimum", 0}}}},
        {"item_ids", "total_cents"});
    if (options.sequence) {
        cart_input["properties"]["request_id"] = request_id_schema();
        cart_input["required"].push_back("request_id");
    }
    const std::string mutation_scope = options.sequence ?
        "is permitted once per distinct request_id; request_id is required. Later request IDs "
        "may save independently, but duplicate IDs fail. " :
        "is permitted once per fixture process; subsequent calls fail. ";
    registry.add({"cart.set_selection",
                  std::string("Save the final five distinct inventory item IDs in the requested order and ") +
                  "their combined discounted price in integer cents. This in-memory mutation "
                  + mutation_scope + "Choose one "
                  "unit per item. It does not calculate or correct the supplied selection.",
                  cart_input,
                  {{"type", "object"}}, false,
                  [&selection, &items, sequence = options.sequence](const Json& args,
                                                                   const CallContext&) {
                      std::lock_guard lock(selection.mutex);
                      const auto request_id = sequence ? args.at("request_id").get<std::string>() :
                                                         std::string();
                      auto& record = sequence ? selection.by_request_id[request_id] :
                                                static_cast<SelectionRecord&>(selection);
                      if (record.mutations != 0)
                          throw Error("AlreadySelected", "The final selection was already saved");
                      const auto ids = args.at("item_ids");
                      const auto total = args.at("total_cents").get<std::int64_t>();
                      for (const auto& id : ids)
                          if (std::none_of(items.begin(), items.end(), [&](const Item& item) {
                                  return item.id == id.get<std::string>();
                              }))
                              throw Error("InvalidParameters", "Unknown synthetic item ID");
                      selection.item_ids = ids;
                      selection.total_cents = total;
                      ++selection.mutations;
                      Json result = {{"saved", true}, {"item_ids", ids}, {"total_cents", total}};
                      if (sequence) {
                          record.item_ids = ids;
                          record.total_cents = total;
                          ++record.mutations;
                          result["request_id"] = request_id;
                      }
                      return result;
                  }});

    // Useful, distinct, harmless catalogue entries unrelated to either task.
    // Each returns only static synthetic metadata, with no business side effects.
    constexpr std::array<std::pair<const char*, const char*>, 12> domains{{
        {"warehouse", "sample warehouse layout"}, {"shipping", "parcel carrier conventions"},
        {"billing", "invoice display preferences"}, {"returns", "return desk reference"},
        {"suppliers", "vendor contact placeholders"}, {"support", "help desk taxonomy"},
        {"compliance", "sample product labeling"}, {"media", "catalogue artwork conventions"},
        {"localization", "translated interface labels"}, {"loyalty", "reward badge labels"},
        {"reporting", "dashboard presentation hints"}, {"maintenance", "demo system metadata"}}};
    constexpr std::array<std::pair<const char*, const char*>, 5> actions{{
        {"get_status", "Read status metadata for"}, {"list_regions", "List example regions for"},
        {"get_help", "Read help text about"}, {"list_labels", "List display labels for"},
        {"get_version", "Read schema version metadata for"}}};
    for (std::size_t index = 0; index < options.tools - 3; ++index) {
            const auto d = (index / actions.size()) % domains.size();
            const auto a = index % actions.size();
            const auto series = index / (domains.size() * actions.size());
            const auto name = std::string(domains[d].first) + "." +
                              (series ? numbered("reference_", series) + "_" : "") + actions[a].first;
            auto description = std::string(actions[a].second) + " " + domains[d].second +
                                     ". Static synthetic reference data with no arguments; "
                                     "this read-only operation has no side effects." +
                                     (series ? " Applies to configuration profile " +
                                               numbered("REF-", series) + ", reference entry " +
                                               std::to_string(index + 1) + "." : "");
            if (!series && options.tools > 63)
                description += " Includes regional defaults and supported display conventions.";
            registry.add({name, description, object_schema(Json::object()),
                          {{"type", "object"}}, true,
                          [name, index](const Json&, const CallContext&) {
                              return Json{{"operation", name}, {"synthetic", true},
                                          {"revision", 1}, {"reference_index", index},
                                          {"labels", {"sample-north", "sample-central",
                                                       "sample-south"}}};
                          }});
    }
}

struct Counters {
    std::uint64_t requests = 0, responses = 0, successes = 0, errors = 0, notifications = 0;
    std::uint64_t request_json_bytes = 0, response_json_bytes = 0;
    double elapsed_ms = 0;
    void add(std::size_t request_bytes, std::size_t response_bytes, bool error, bool notification,
             bool response, double elapsed) {
        ++requests;
        responses += response;
        errors += error;
        successes += !error;
        notifications += notification;
        request_json_bytes += request_bytes;
        response_json_bytes += response_bytes;
        elapsed_ms += elapsed;
    }
    Json json() const {
        return {{"requests", requests}, {"responses", responses}, {"successes", successes},
                {"errors", errors}, {"notifications", notifications},
                {"request_json_bytes", request_json_bytes},
                {"response_json_bytes", response_json_bytes}, {"elapsed_ms", elapsed_ms}};
    }
};

class Audit {
    std::mutex mutex_;
    Counters total_, bootstrap_, business_;
    std::map<std::string, Counters> methods_, tools_, native_tools_;
    std::map<std::string, std::map<std::string, std::uint64_t>> native_by_request_;
    Json events_ = Json::array();
    std::uint64_t next_sequence_ = 0, write_errors_ = 0;
    std::ofstream live_;
    Clock::time_point origin_ = Clock::now();

    struct NativeObservations {
        std::mutex mutex;
        std::map<std::string, std::uint64_t> tools;
        std::map<std::string, std::map<std::string, std::uint64_t>> by_request;
    };

    static std::int64_t unix_ms() {
        return std::chrono::duration_cast<std::chrono::milliseconds>(
                   std::chrono::system_clock::now().time_since_epoch()).count();
    }

  public:
    explicit Audit(const std::filesystem::path& path)
        : live_(path, std::ios::binary | std::ios::trunc) {
        if (!live_)
            throw Error("ReportWriteFailed", "Cannot open live benchmark audit");
    }

    Json handle(McpServer& server, const Json& request, const CallContext& context) {
        const auto started = Clock::now();
        const auto started_unix_ms = unix_ms();
        const auto method = request.is_object() ? request.value("method", Json()) : Json();
        const auto method_name = method.is_string() ? method.get<std::string>() : "<invalid>";
        const auto params = request.is_object() ? request.value("params", Json()) : Json();
        const auto tool = method_name == "tools/call" && params.is_object()
                              ? params.value("name", Json()) : Json();
        const auto tool_name = tool.is_string() ? tool.get<std::string>() : std::string();
        std::string native_tool;
        if (tool_name == "cy_tools_call" && params.contains("arguments") &&
            params["arguments"].is_object()) {
            const auto name = params["arguments"].value("name", Json());
            if (name.is_string())
                native_tool = name.get<std::string>();
        } else if (!tool_name.empty() && !tool_name.starts_with("cy_")) {
            native_tool = tool_name;
        }
        const bool bootstrap = method_name == "initialize" || method_name == "server/discover" ||
                               method_name == "notifications/initialized" || method_name == "ping" ||
                               method_name == "tools/list" || method_name == "cymcp/tools/get" ||
                               method_name == "resources/list" ||
                               method_name == "resources/templates/list" ||
                               tool_name == "cy_tools_search" || tool_name == "cy_tools_describe";
        std::uint64_t sequence;
        {
            std::lock_guard lock(mutex_);
            sequence = ++next_sequence_;
        }
        auto observed = std::make_shared<NativeObservations>();
        auto measured = context;
        measured.events = [observed, previous = context.events](const Event& event) {
            if (event.type != "benchmark.native_call") {
                if (previous)
                    previous(event);
                return;
            }
            const auto name = event.data.at("name").get<std::string>();
            const auto id = event.data.value("request_id", std::string());
            std::lock_guard lock(observed->mutex);
            ++observed->tools[name];
            if (!id.empty())
                ++observed->by_request[id][name];
        };
        auto reply = server.handle(request, measured);
        const auto finished = Clock::now();
        const auto finished_unix_ms = unix_ms();
        const auto elapsed = std::chrono::duration<double, std::milli>(Clock::now() - started).count();
        const bool error = reply.is_object() &&
                           (reply.contains("error") ||
                            (reply.contains("result") && reply["result"].is_object() &&
                             reply["result"].value("isError", false)));
        const bool notification = request.is_object() && !request.contains("id");
        const auto request_bytes = request.dump().size();
        const auto response_bytes = reply.is_null() ? 0 : reply.dump().size();
        Json native_calls = Json::object(), native_requests = Json::object();
        std::uint64_t native_call_count = 0;
        {
            std::lock_guard lock(observed->mutex);
            for (const auto& [name, count] : observed->tools) {
                native_calls[name] = count;
                native_call_count += count;
            }
            for (const auto& [id, tools] : observed->by_request)
                for (const auto& [name, count] : tools)
                    native_requests[id][name] = count;
        }
        // Only whitelisted correlation metadata is retained. Arguments, code,
        // results and free-form _meta fields are never written to the audit.
        Json parent_request_id = nullptr, parent_turn = nullptr;
        if (params.is_object() && params.contains("_meta") && params["_meta"].is_object()) {
            const auto& meta = params["_meta"];
            for (const auto* key : {"benchmark/request_id", "request_id"})
                if (meta.contains(key) && meta[key].is_string())
                    parent_request_id = meta[key];
            for (const auto* key : {"benchmark/turn", "turn"})
                if (meta.contains(key) && meta[key].is_number_integer())
                    parent_turn = meta[key];
        }
        std::lock_guard lock(mutex_);
        auto add = [&](Counters& counters) {
            counters.add(request_bytes, response_bytes, error, notification, !reply.is_null(), elapsed);
        };
        add(total_);
        add(bootstrap ? bootstrap_ : business_);
        add(methods_[method_name]);
        if (!tool_name.empty())
            add(tools_[tool_name]);
        if (!native_tool.empty())
            add(native_tools_[native_tool]);
        for (auto it = native_requests.begin(); it != native_requests.end(); ++it)
            for (auto tool_it = it.value().begin(); tool_it != it.value().end(); ++tool_it)
                native_by_request_[it.key()][tool_it.key()] += tool_it.value().get<std::uint64_t>();
        Json event = {{"sequence", sequence}, {"phase", bootstrap ? "bootstrap" : "business"},
                      {"started_unix_ms", started_unix_ms}, {"finished_unix_ms", finished_unix_ms},
                      {"monotonic_start_ms", std::chrono::duration<double, std::milli>(
                                                 started - origin_).count()},
                      {"monotonic_end_ms", std::chrono::duration<double, std::milli>(
                                               finished - origin_).count()},
                      {"rpc_id", request.is_object() ? request.value("id", Json()) : Json()},
                      {"parent_request_id", parent_request_id}, {"parent_turn", parent_turn},
                      {"method", method_name}, {"tool", tool_name},
                      {"native_tool_if_visible", native_tool},
                      {"native_calls_observed", native_call_count},
                      {"native_calls_by_tool", native_calls},
                      {"native_calls_by_request_id", native_requests},
                      {"request_json_bytes", request_bytes},
                      {"response_json_bytes", response_bytes},
                      {"status", error ? "error" : "ok"}, {"elapsed_ms", elapsed}};
        events_.push_back(event);
        live_ << event.dump() << '\n';
        live_.flush();
        if (!live_)
            ++write_errors_;
        return reply;
    }

    Json native_by_request_id() {
        std::lock_guard lock(mutex_);
        Json result = Json::object();
        for (const auto& [id, tools] : native_by_request_)
            for (const auto& [name, count] : tools)
                result[id][name] = count;
        return result;
    }
    Json json() {
        std::lock_guard lock(mutex_);
        auto map_json = [](const auto& source) {
            Json result = Json::object();
            for (const auto& [name, counters] : source)
                result[name] = counters.json();
            return result;
        };
        std::sort(events_.begin(), events_.end(), [](const Json& a, const Json& b) {
            return a.at("sequence").get<std::uint64_t>() < b.at("sequence").get<std::uint64_t>();
        });
        return {{"total", total_.json()},
                {"phases", {{"bootstrap", bootstrap_.json()}, {"business", business_.json()}}},
                {"by_method", map_json(methods_)}, {"by_tool", map_json(tools_)},
                {"by_native_tool_if_visible", map_json(native_tools_)}, {"events", events_},
                {"audit_write_errors", write_errors_}};
    }
};

void write_json(const std::filesystem::path& path, const Json& value) {
    std::ofstream out(path, std::ios::binary | std::ios::trunc);
    if (!out || !(out << value.dump(2) << '\n'))
        throw Error("ReportWriteFailed", "Cannot write benchmark report: " + path_utf8(path));
    out.close();
    if (!out)
        throw Error("ReportWriteFailed", "Cannot close benchmark report: " + path_utf8(path));
}

Json selection_json(Selection& selection, const Json& oracle, bool sequence) {
    std::lock_guard lock(selection.mutex);
    const auto& expected = oracle.at("tasks").at("complex").at("expected");
    Json saved = {{"mutation_attempts", selection.attempts}, {"mutation_count", selection.mutations},
                  {"item_ids", selection.item_ids}, {"total_cents", selection.total_cents},
                  {"matches_oracle", selection.mutations == 1 &&
                                         selection.item_ids == expected.at("item_ids") &&
                                         selection.total_cents == expected.at("total_cents")},
                  {"by_request_id", Json::object()}};
    if (!sequence)
        return saved;
    std::map<std::string, const Json*> expected_turns;
    for (const auto& turn : oracle.at("sequence"))
        expected_turns[turn.at("request_id").get<std::string>()] = &turn;
    bool all_correct = true;
    std::uint64_t completed = 0;
    for (const auto& [id, record] : selection.by_request_id) {
        const auto found = expected_turns.find(id);
        const bool known = found != expected_turns.end();
        const auto expected_mutations = known ? found->second->at("expected_mutations").get<int>() : -1;
        bool matches = false;
        if (expected_mutations == 0)
            matches = record.attempts == 0 && record.mutations == 0;
        else if (expected_mutations == 1) {
            const auto& answer = found->second->at("expected");
            matches = record.attempts == 1 && record.mutations == 1 &&
                      record.item_ids == answer.at("item_ids") &&
                      record.total_cents == answer.at("total_cents");
            completed += matches;
        }
        all_correct = all_correct && matches;
        saved["by_request_id"][id] = {{"mutation_attempts", record.attempts},
                                       {"mutation_count", record.mutations},
                                       {"item_ids", record.item_ids},
                                       {"total_cents", record.total_cents},
                                       {"expected_mutations", expected_mutations},
                                       {"matches_oracle", matches}};
    }
    saved["matches_oracle"] = all_correct;
    saved["sequence_completed_complex_requests"] = completed;
    saved["sequence_expected_complex_requests"] = 20;
    return saved;
}

std::size_t bounded_number(const std::string& value, std::size_t minimum, std::size_t maximum,
                            const std::string& option) {
    std::size_t result = 0;
    const auto parsed = std::from_chars(value.data(), value.data() + value.size(), result);
    if (parsed.ec != std::errc() || parsed.ptr != value.data() + value.size() ||
        result < minimum || result > maximum)
        throw Error("InvalidArguments", option + " must be an integer in " +
                                            std::to_string(minimum) + ".." + std::to_string(maximum));
    return result;
}

int run(int argc, char** argv) {
    std::string mode;
    std::filesystem::path output;
    FixtureOptions options;
    for (int i = 1; i < argc; ++i) {
        const std::string option = argv[i];
        if (option == "--help") {
            std::cout << "Usage: cymcp_agent_mcp_fixture --mode direct|gateway|code --output DIR "
                         "[--tools 3..10000] [--page-size 1..1000] [--sequence]\n"
                         "Keeps running until one stdin line or EOF; reports stay outside MCP.\n";
            return 0;
        }
        if (option == "--sequence") {
            options.sequence = true;
            continue;
        }
        if ((option == "--mode" || option == "--output" || option == "--tools" ||
             option == "--page-size") && i + 1 < argc) {
            const std::string value = argv[++i];
            if (option == "--mode")
                mode = value;
            else if (option == "--output")
                output = std::filesystem::u8path(value);
            else if (option == "--tools")
                options.tools = bounded_number(value, 3, 10000, option);
            else
                options.page_size = bounded_number(value, 1, 1000, option);
        } else {
            throw Error("InvalidArguments", "Expected --mode direct|gateway|code --output DIR");
        }
    }
    if ((mode != "direct" && mode != "gateway" && mode != "code") || output.empty())
        throw Error("InvalidArguments", "Expected --mode direct|gateway|code --output DIR");
    std::filesystem::create_directories(output);
    // Refuse to overwrite an earlier run (and its oracle) accidentally.
    for (const auto* name : {"ready.json", "oracle.json", "stats.json", "audit.jsonl", "catalogue.json"})
        if (std::filesystem::exists(output / name))
            throw Error("OutputExists", "Use a fresh benchmark output directory");

    const auto items = make_items();
    auto oracle = make_oracle(items, options);
    Selection selection;
    if (options.sequence)
        for (const auto& turn : oracle.at("sequence"))
            selection.by_request_id.emplace(turn.at("request_id").get<std::string>(), SelectionRecord{});
    auto native = std::make_shared<Registry>(Policy(
        [&selection, sequence = options.sequence](const CallContext& context,
                                                  const std::string& name, const Json& args) {
            // Count all native attempts, including input-schema failures, without
            // making successful final writes replayable.
            const auto id = observable_request_id(args);
            if (context.events)
                context.events({"benchmark.native_call", {{"name", name}, {"request_id", id}}});
            if (name == "cart.set_selection") {
                std::lock_guard lock(selection.mutex);
                ++selection.attempts;
                if (sequence)
                    ++selection.by_request_id[id.empty() ? "<missing-or-invalid>" : id].attempts;
            }
            return Decision::allow;
        }));
    auto native_performance = std::make_shared<PerformanceMonitor>();
    native->set_performance_monitor(native_performance);
    register_tools(*native, items, selection, options);
    const auto catalogue = native->describe();
    oracle["dataset"]["catalogue_json_bytes"] = catalogue.dump().size();
    oracle["dataset"]["catalogue_sha256"] = sha256(catalogue.dump());
    write_json(output / "catalogue.json", catalogue);
    write_json(output / "oracle.json", oracle);
    std::shared_ptr<const Registry> exposed = native;
    std::unique_ptr<ToolGateway> gateway;
    std::unique_ptr<CodeModeGateway> code;
    McpServerOptions mcp_options;
    mcp_options.page_size = options.page_size;
    if (mode == "gateway") {
        gateway = std::make_unique<ToolGateway>(native);
        exposed = gateway->tools();
        mcp_options.resources = gateway->resources();
    } else if (mode == "code") {
        code = std::make_unique<CodeModeGateway>(native);
        exposed = code->tools();
        mcp_options.resources = code->resources();
    }
    McpServer mcp(*exposed, "CyMCP synthetic agent benchmark", mcp_options);
    Audit audit(output / "audit.jsonl");
    auto endpoint = [&](const Json& request, const CallContext& context) {
        return audit.handle(mcp, request, context);
    };
    LocalMcpEndpoint advertised;
    advertised.name = "CyMCP synthetic agent benchmark";
    advertised.version = "1";
    advertised.handler = endpoint;
    LocalHttpServer server(LocalHttpServer::UnauthenticatedLoopback{}, endpoint, 4,
                           4 * 1024 * 1024, advertised);
    const auto started = Clock::now();
    const auto port = server.start();
    const Json ready = {{"schema_version", 1}, {"mode", mode},
                        {"endpoint", "http://127.0.0.1:" + std::to_string(port) + "/mcp"},
                        {"protocol_version", "2025-11-25"},
                        {"native_tool_count", native->size()},
                        {"exposed_tool_count", exposed->size()},
                        {"page_size", options.page_size},
                        {"gateway_search_page_size", 20},
                        {"sequence_enabled", options.sequence},
                        {"catalogue_json_bytes", oracle.at("dataset").at("catalogue_json_bytes")}};
    write_json(output / "ready.json", ready);
    std::cout << ready.dump() << '\n' << std::flush;
    std::string stop_line;
    std::getline(std::cin, stop_line);
    mcp.cancel_all();
    server.stop(); // Cancels and joins request workers before taking final snapshots.
    const auto duration_ms =
        std::chrono::duration<double, std::milli>(Clock::now() - started).count();
    const auto saved = selection_json(selection, oracle, options.sequence);
    auto performance = native_performance->snapshot();
    std::uint64_t calls = 0, errors = 0;
    for (const auto& row : performance.at("operations")) {
        calls += row.at("calls").get<std::uint64_t>();
        errors += row.at("errors").get<std::uint64_t>();
    }
    write_json(output / "stats.json",
               {{"schema_version", 1}, {"mode", mode}, {"dataset", oracle.at("dataset")},
                {"sequence_enabled", options.sequence}, {"page_size", options.page_size},
                {"duration_ms", duration_ms},
                {"measurement", {{"unit", "UTF-8 JSON bytes"},
                                  {"canonicalization", "nlohmann::json dump(): compact, sorted "
                                                       "object keys, ensure_ascii=false"},
                                  {"includes", "Parsed MCP requests and returned JSON-RPC replies; "
                                               "both content.text and structuredContent are counted"},
                                  {"excludes", "HTTP/TCP framing, HTTP session headers, discovery "
                                               "advertisement, transport-rejected requests"},
                                  {"null_reply_bytes", 0},
                                  {"phase_rule", "bootstrap: initialize, server/discover, "
                                                 "notifications/initialized, ping, tools/list, "
                                                 "cymcp/tools/get, resources/list, "
                                                 "resources/templates/list, cy_tools_search, "
                                                 "cy_tools_describe; business: all others"}}},
                {"mcp", audit.json()},
                {"native_registry", {{"calls", calls}, {"successes", calls - errors},
                                      {"errors", errors}, {"performance", performance},
                                      {"by_request_id", audit.native_by_request_id()}}},
                {"selection", saved}});
    return 0;
}
} // namespace

int main(int argc, char** argv) {
    try {
        return run(argc, argv);
    } catch (const std::exception& error) {
        std::cerr << error.what() << '\n';
        return 1;
    }
}
