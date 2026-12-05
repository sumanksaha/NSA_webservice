// Shared JavaScript utilities for inspection module

/**
 * Sort table by column - works with URL-based sorting
 * @param {string} column - Column name to sort by
 * @param {Object} options - Optional configuration
 * @param {string} options.defaultSortBy - Default sort column
 * @param {string} options.defaultSortOrder - Default sort order
 * @param {Array<string>} options.preserveParams - Additional query params to preserve
 */
function sortTable(column, options = {}) {
    const defaultSortBy = options.defaultSortBy || "inspection_date";
    const defaultSortOrder = options.defaultSortOrder || "desc";
    const preserveParams = options.preserveParams || [];

    let sortBy = column;
    let sortOrder = "asc";

    const urlParams = new URLSearchParams(window.location.search);
    const currentSortBy = urlParams.get("sort_by") || defaultSortBy;
    const currentSortOrder = urlParams.get("sort_order") || defaultSortOrder;

    if (currentSortBy === column) {
        sortOrder = currentSortOrder === "asc" ? "desc" : "asc";
    }

    urlParams.set("sort_by", sortBy);
    urlParams.set("sort_order", sortOrder);

    // Preserve additional parameters
    preserveParams.forEach(param => {
        const value = urlParams.get(param);
        if (value) {
            urlParams.set(param, value);
        }
    });

    window.location.search = urlParams.toString();
}

// Make sortTable globally available
window.sortTable = sortTable;