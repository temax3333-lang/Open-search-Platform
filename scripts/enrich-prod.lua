function enrich(tag, ts, record)
    local k = record["kubernetes"]

    if type(k) ~= "table" then
        return -1, ts, record
    end

    local ns = k["namespace_name"]
    local service = k["container_name"]

    if not ns or not service then
        return -1, ts, record
    end

    -- Exclude infrastructure logs from this application-logging rollout.
    if ns == "monitoring" or
       ns == "kube-system" or
       ns == "longhorn-system" or
       ns == "cert-manager" or
       string.match(ns, "^cattle%-") or
       string.match(ns, "^fleet%-") then
        return -1, ts, record
    end

    record["serviceName"] = service
    record["namespace"] = ns
    record["environment"] = "production"

    -- Do not forward pod annotations into the log index.
    k["annotations"] = nil

    return 1, ts, record
end
