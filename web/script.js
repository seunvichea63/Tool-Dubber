// Function នេះនឹងត្រូវហៅនៅពេលអ្នកចុចប៊ូតុង "Render Video"
async function testPython() {
    let output = document.getElementById("output-text");
    output.style.color = "#00C6FF";
    output.innerText = "កំពុងទាក់ទងទៅកាន់ Python...";

    // ហៅ Function ពី Python ដែលមានឈ្មោះថា python_hello
    let response = await eel.python_hello("Admin")();
    
    // បង្ហាញលទ្ធផលនៅលើអេក្រង់
    output.innerText = response;
}